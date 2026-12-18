# SPDX-License-Identifier: Apache-2.0
"""Where things are on a sheet, and where they are in each other's way. These tools only read."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from itertools import combinations
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from open_kicad_mcp.kicad.board.geometry import Box
from open_kicad_mcp.kicad.schematic.connectivity import Label, Wire, distance, segments
from open_kicad_mcp.kicad.schematic.geometry import (
    Body,
    Page,
    crosses,
    crosses_body,
    inside,
    meet,
    overlap,
    page_of,
    pairs,
    pins_on_wires,
    read_bodies,
    wire_overlaps,
)
from open_kicad_mcp.kicad.schematic.hierarchy import node_property, unescape
from open_kicad_mcp.kicad.schematic.legibility import (
    KINDS,
    Drawing,
    FreeText,
    Item,
    LabelText,
    ProblemKind,
    find_problems,
)
from open_kicad_mcp.kicad.schematic.symbols import PlacedSymbol, mm, node_point, to_units
from open_kicad_mcp.kicad.schematic.texts import FieldText
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from ..analysis.common import (
    PointItem,
    Position,
    Region,
    Sheet,
    WireItem,
    load_sheet,
    no_reference,
    point_item,
    wire_item,
    xy,
)
from ..analysis.sheet import SheetInput, SheetOutput
from .common import Bounds, bad_argument

LabelType = Literal["local", "global", "hierarchical"]


def _labels(sheet: Sheet) -> list[Label]:
    return [label for label in sheet.graph.labels if label.type != "directive"]


def _unresolved(sheet: Sheet, bodies: Iterable[Body]) -> list[str]:
    return list(dict.fromkeys(sheet.reference(b.symbol) for b in bodies if b.box is None))


# check_schematic_overlaps -----------------------------------------------------------------------


class OverlapsInput(SheetInput):
    tolerance: float = Field(
        0.5,
        ge=0,
        allow_inf_nan=False,
        description="How close (mm) label anchors or parallel wires count as overlapping.",
    )
    kinds: list[Literal["component", "label", "wire"]] = Field(
        default=["component", "label", "wire"], min_length=1
    )


class ComponentOverlap(Record):
    kind: Literal["component_overlap"] = "component_overlap"
    a: str
    unit_a: int
    b: str
    unit_b: int
    power: bool = Field(description="Both are power symbols.")
    detection: Literal["symbol_geometry", "origin_fallback"]
    overlap_x_mm: float | None = None
    overlap_y_mm: float | None = None
    bounds_a: Bounds | None = None
    bounds_b: Bounds | None = None
    x: float | None = None
    y: float | None = None
    distance: float | None = None


class OverlappingLabel(Record):
    uuid: str
    type: LabelType
    text: str
    x: float
    y: float


class LabelOverlap(Record):
    kind: Literal["label_overlap"] = "label_overlap"
    a: OverlappingLabel
    b: OverlappingLabel
    distance: float
    same_net: bool = Field(description="False when the names differ.")


class WireOverlap(Record):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    kind: Literal["wire_overlap"] = "wire_overlap"
    wire_a: str
    wire_b: str
    overlap_length: float
    start: Position = Field(serialization_alias="from")
    to: Position


Overlap = Annotated[ComponentOverlap | LabelOverlap | WireOverlap, Field(discriminator="kind")]


class OverlapsOutput(SheetOutput):
    overlap_count: int
    counts: dict[str, int]
    bounds_resolved: int
    bounds_unresolved: list[str]
    overlaps: list[Overlap]


async def check_schematic_overlaps(args: OverlapsInput, ctx: ToolContext) -> OverlapsOutput:
    sheet = load_sheet(args.schematic, ctx)
    tolerance = to_units(args.tolerance)
    bodies = read_bodies(sheet.file.root, sheet.graph.symbols)
    unresolved = _unresolved(sheet, bodies)
    found: list[ComponentOverlap | LabelOverlap | WireOverlap] = []
    if "component" in args.kinds:
        found += _component_overlaps(sheet, bodies, tolerance)
    if "label" in args.kinds:
        for a, b in combinations(_labels(sheet), 2):
            apart = distance(a.at, b.at)
            if apart <= tolerance:
                found.append(
                    LabelOverlap(
                        a=_overlapping(a),
                        b=_overlapping(b),
                        distance=round(mm(apart), 4),
                        same_net=a.text == b.text,
                    )
                )
    if "wire" in args.kinds:
        for item in wire_overlaps(sheet.graph.wires, tolerance):
            found.append(
                WireOverlap(
                    wire_a=item.a.uuid,
                    wire_b=item.b.uuid,
                    overlap_length=round(mm(distance(item.start, item.end)), 4),
                    start=Position(**xy(item.start)),
                    to=Position(**xy(item.end)),
                )
            )
    return OverlapsOutput(
        revision=sheet.file.revision,
        overlap_count=len(found),
        counts={f"{kind}_overlap": 0 for kind in args.kinds} | Counter(o.kind for o in found),
        bounds_resolved=sum(b.box is not None for b in bodies),
        bounds_unresolved=unresolved,
        overlaps=found,
    )


def _overlapping(label: Label) -> OverlappingLabel:
    assert label.type != "directive"
    return OverlappingLabel(uuid=label.uuid, type=label.type, text=label.text, **xy(label.at))


def _component_overlaps(
    sheet: Sheet, bodies: Sequence[Body], tolerance: int
) -> list[ComponentOverlap]:
    def record(a: Body, b: Body, **fields: Any) -> ComponentOverlap:
        return ComponentOverlap(
            a=sheet.reference(a.symbol),
            unit_a=a.symbol.unit,
            b=sheet.reference(b.symbol),
            unit_b=b.symbol.unit,
            power=a.symbol.is_power and b.symbol.is_power,
            **fields,
        )

    found: list[ComponentOverlap] = []
    known = [(b, b.box) for b in bodies if b.box is not None]
    for (a, first), (b, second) in pairs(known, lambda item: item[1], -1):
        depth = overlap(first, second)
        found.append(
            record(
                a,
                b,
                detection="symbol_geometry",
                overlap_x_mm=mm(depth[0]),
                overlap_y_mm=mm(depth[1]),
                bounds_a=Bounds.of(first),
                bounds_b=Bounds.of(second),
            )
        )
    for a, b in combinations(bodies, 2):
        if a.box is not None and b.box is not None:
            continue
        apart = distance(a.symbol.at, b.symbol.at)
        if apart < tolerance:
            found.append(
                record(
                    a,
                    b,
                    detection="origin_fallback",
                    distance=round(mm(apart), 4),
                    **xy(a.symbol.at),
                )
            )
    return found


# find_wires_crossing_symbols --------------------------------------------------------------------


class CrossingInput(SheetInput):
    references: list[str] | None = Field(None, min_length=1, description="Only these symbols.")


class Crossing(Record):
    wire: WireItem
    reference: str
    unit: int
    lib_id: str


class PinOnWire(Record):
    reference: str
    unit: int
    pin: str
    x: float
    y: float
    wire_uuid: str


class CrossingOutput(SheetOutput):
    crossing_count: int
    crossings: list[Crossing]
    pins_on_wire_interior_count: int
    pins_on_wire_interior: list[PinOnWire] = Field(
        description="Pins that a wire passes without a junction, so they are not connected to it."
    )


async def find_wires_crossing_symbols(args: CrossingInput, ctx: ToolContext) -> CrossingOutput:
    sheet = load_sheet(args.schematic, ctx)
    wanted = chosen_symbols(sheet, args.references)
    crossings = [
        Crossing(
            wire=wire_item(wire),
            reference=sheet.reference(body.symbol),
            unit=body.symbol.unit,
            lib_id=body.symbol.lib_id,
        )
        for body in read_bodies(sheet.file.root, wanted)
        if not body.symbol.is_power
        for wire in sheet.graph.wires
        if crosses_body(wire, body)
    ]
    uuids = {s.uuid for s in wanted}
    pins = [
        PinOnWire(
            reference=sheet.reference(pin.symbol),
            unit=pin.symbol.unit,
            pin=pin.pin.number,
            wire_uuid=wire.uuid,
            **xy(pin.at),
        )
        for pin, wire in pins_on_wires(
            sheet.graph, [p for p in sheet.graph.pins if p.symbol.uuid in uuids]
        )
    ]
    return CrossingOutput(
        revision=sheet.file.revision,
        crossing_count=len(crossings),
        crossings=crossings,
        pins_on_wire_interior_count=len(pins),
        pins_on_wire_interior=pins,
    )


def chosen_symbols(sheet: Sheet, references: list[str] | None) -> list[PlacedSymbol]:
    """The symbols with these references, or all. Raises for a reference that is not there."""
    symbols = sheet.graph.symbols
    if references is None:
        return list(symbols)
    known = {sheet.reference(s) for s in symbols}
    for reference in references:
        if reference not in known:
            raise no_reference(reference, sheet.file.path, known)
    return [s for s in symbols if sheet.reference(s) in references]


# check_schematic_legibility ---------------------------------------------------------------------


class LegibilityInput(SheetInput):
    max_problems: int = Field(
        200, ge=1, le=5000, description="How many to list. The counts are always complete."
    )
    kinds: list[ProblemKind] = Field(default=list(KINDS), min_length=1)


class PageSize(Record):
    paper: str
    width: float
    height: float

    @classmethod
    def of(cls, page: Page) -> PageSize:
        return cls(paper=page.paper, width=page.width, height=page.height)


class ProblemItem(Record):
    type: Literal["field", "label", "text", "symbol", "wire"]
    reference: str | None = None
    field: str | None = None
    uuid: str | None = None
    text: str | None = None


class ProblemBox(Record):
    x0: float
    y0: float
    x1: float
    y1: float


class LegibilityProblem(Record):
    kind: ProblemKind
    items: list[ProblemItem]
    box: ProblemBox


class LegibilityOutput(SheetOutput):
    page: PageSize
    total: int
    counts: dict[ProblemKind, int]
    truncated: bool
    problems: list[LegibilityProblem]


async def check_schematic_legibility(args: LegibilityInput, ctx: ToolContext) -> LegibilityOutput:
    sheet = load_sheet(args.schematic, ctx)
    drawing = Drawing(sheet.file.root, sheet.graph, sheet.reference)
    found = find_problems(drawing, args.kinds)
    counted = Counter(p.kind for p in found)
    return LegibilityOutput(
        revision=sheet.file.revision,
        page=PageSize.of(drawing.page),
        total=len(found),
        counts={kind: counted[kind] for kind in KINDS if kind in args.kinds},
        truncated=len(found) > args.max_problems,
        problems=[
            LegibilityProblem(
                kind=p.kind,
                items=[_problem_item(sheet, item) for item in p.items],
                box=ProblemBox(
                    x0=round(mm(p.box.x_min), 2),
                    y0=round(mm(p.box.y_min), 2),
                    x1=round(mm(p.box.x_max), 2),
                    y1=round(mm(p.box.y_max), 2),
                ),
            )
            for p in found[: args.max_problems]
        ],
    )


def _problem_item(sheet: Sheet, item: Item) -> ProblemItem:
    match item:
        case FieldText():
            return ProblemItem(
                type="field",
                reference=sheet.reference(item.symbol),
                field=item.name,
                uuid=item.symbol.uuid,
                text=item.text,
            )
        case LabelText():
            return ProblemItem(type="label", uuid=item.label.uuid, text=item.label.text)
        case FreeText():
            return ProblemItem(type="text", uuid=item.uuid, text=item.text)
        case Body():
            return ProblemItem(
                type="symbol", reference=sheet.reference(item.symbol), uuid=item.symbol.uuid
            )
        case Wire():
            return ProblemItem(type="wire", uuid=item.uuid)


# get_schematic_layout ---------------------------------------------------------------------------


class LayoutInput(SheetInput):
    region: Region | None = Field(None, description="Only what is in this rectangle (mm).")
    include_wires: bool = True
    include_labels: bool = True
    include_pins: bool = Field(False, description="Add where each pin connects.")
    include_sheets: bool = True


class LayoutPin(Record):
    pin: str
    name: str
    x: float
    y: float


class LayoutComponent(Record):
    reference: str
    lib_id: str
    value: str
    unit: int
    x: float
    y: float
    rotation: int
    mirror_x: bool
    mirror_y: bool
    is_power: bool
    bounds: Bounds | None = Field(
        description="Drawing and pins, without texts. Null when the sheet does not have the symbol."
    )
    pins: list[LayoutPin] | None = None


class BoundingBox(Bounds):
    width: float
    height: float


class LayoutLabel(Record):
    uuid: str
    net: str
    type: LabelType
    x: float
    y: float
    rotation: int


class LayoutSheetPin(Record):
    uuid: str
    name: str
    x: float
    y: float


class LayoutSheet(Record):
    name: str
    uuid: str
    x: float
    y: float
    width: float
    height: float
    pins: list[LayoutSheetPin]


class LayoutOutput(SheetOutput):
    page: PageSize
    region: Region | None
    component_count: int
    components: list[LayoutComponent]
    bounding_box: BoundingBox | None = Field(description="Around the listed components.")
    bounds_resolved: int
    bounds_unresolved: list[str]
    wires: list[WireItem]
    labels: list[LayoutLabel]
    label_count: int
    junctions: list[PointItem]
    no_connects: list[PointItem]
    sheets: list[LayoutSheet]


async def get_schematic_layout(args: LayoutInput, ctx: ToolContext) -> LayoutOutput:
    region = args.region.box if args.region is not None else None
    if region is not None and min(region.width, region.height) <= 0:
        raise bad_argument("region", "region_empty", "The region has no area.")
    sheet = load_sheet(args.schematic, ctx)
    graph = sheet.graph

    def shown(point: tuple[int, int]) -> bool:
        return region is None or inside(point, region)

    def touches(box: Box) -> bool:
        return region is None or meet(box, region, 1)  # the edge of the region belongs to it

    bodies = [
        b
        for b in read_bodies(sheet.file.root, graph.symbols)
        if (touches(b.box) if b.box is not None else shown(b.symbol.at))
    ]
    labels = [x for x in _labels(sheet) if shown(x.at)] if args.include_labels else []
    wires = [
        w
        for w in (graph.wires if args.include_wires else ())
        if region is None or any(crosses(s, region, closed=True) for s in segments(w))
    ]
    whole = Box.union(b.box for b in bodies)
    return LayoutOutput(
        revision=sheet.file.revision,
        page=PageSize.of(page_of(sheet.file.root)),
        region=args.region,
        component_count=len(bodies),
        components=[_component(sheet, b, pins=args.include_pins) for b in bodies],
        bounding_box=None
        if whole is None
        else BoundingBox(
            **Bounds.of(whole).model_dump(), width=mm(whole.width), height=mm(whole.height)
        ),
        bounds_resolved=sum(b.box is not None for b in bodies),
        bounds_unresolved=_unresolved(sheet, bodies),
        wires=[wire_item(w) for w in wires],
        labels=[
            LayoutLabel(uuid=x.uuid, net=x.text, type=x.type, rotation=x.rotation, **xy(x.at))
            for x in labels
            if x.type != "directive"
        ],
        label_count=len(labels),
        junctions=[point_item(j) for j in graph.junctions if shown(j.at)],
        no_connects=[point_item(n) for n in graph.no_connects if shown(n.at)],
        sheets=[
            record
            for record, box in (_sheet_boxes(sheet) if args.include_sheets else ())
            if touches(box)
        ],
    )


def _component(sheet: Sheet, body: Body, *, pins: bool) -> LayoutComponent:
    symbol = body.symbol
    return LayoutComponent(
        reference=sheet.reference(symbol),
        lib_id=symbol.lib_id,
        value=symbol.stored_value,
        unit=symbol.unit,
        rotation=symbol.rotation,
        mirror_x=symbol.mirror == "x",
        mirror_y=symbol.mirror == "y",
        is_power=symbol.is_power,
        bounds=Bounds.of(body.box) if body.box is not None else None,
        pins=[LayoutPin(pin=p.number, name=p.name, **xy(p.at)) for p in symbol.pins]
        if pins
        else None,
        **xy(symbol.at),
    )


def _sheet_boxes(sheet: Sheet) -> list[tuple[LayoutSheet, Box]]:
    found: list[tuple[LayoutSheet, Box]] = []
    for node in sheet.file.root.find_all("sheet"):
        (x, y), (width, height) = node_point(node.find("at")), node_point(node.find("size"))
        uuid = node.value_of("uuid") or ""
        record = LayoutSheet(
            name=unescape(node_property(node, "Sheetname", "Sheet name")),
            uuid=uuid,
            x=mm(x),
            y=mm(y),
            width=mm(width),
            height=mm(height),
            pins=[
                LayoutSheetPin(uuid=p.uuid, name=p.name, **xy(p.at))
                for p in sheet.graph.sheet_pins
                if p.box_uuid == uuid
            ],
        )
        found.append((record, Box(x, y, x + width, y + height)))
    return found
