# SPDX-License-Identifier: Apache-2.0
"""``estimate_cost``: an offline, indicative price from the saved board (A-EXP-15, A-EXP-16)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from pydantic import Field

from open_kicad_mcp.handles import file_revision
from open_kicad_mcp.kicad.board.footprint_model import to_board
from open_kicad_mcp.kicad.board.geometry import Box, Point, polygon_area
from open_kicad_mcp.kicad.board.items import point_of, points_of
from open_kicad_mcp.kicad.board.measure import shape_points
from open_kicad_mcp.kicad.board.model import BoardDoc
from open_kicad_mcp.kicad.board.outline import classify_outline
from open_kicad_mcp.kicad.board.zones import loop_points
from open_kicad_mcp.kicad.export import input_path
from open_kicad_mcp.kicad.sexpr import Node, build, read_bytes
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput, ToolOutput

from ..review.manufacturing import resolve_fab_house
from .boards import invalid

MODEL_VERSION = 1
FLAT_MM = 0.005
MM2_PER_IN2 = 25.4 * 25.4
DISCLAIMER = (
    "These figures are indicative only, from a fixed offline model. They are not a quote: ask "
    "the fab house for a real price."
)
NOTES = [
    "Prices are indicative.",
    "Board size is not priced for jlcpcb, pcbway or generic.",
    "Surface finish, colour, thickness, shipping and taxes are not included.",
]


# A-EXP-16 ---------------------------------------------------------------------------------------


def _moved(part: Node, item: Node) -> Node | None:
    """A footprint's Edge.Cuts graphic as the board-level graphic it draws."""

    def at(name: str) -> Node:
        x, y = to_board(part, point_of(item, name))
        return build(name, x, y)

    kind = item.head.removeprefix("fp_")
    if kind == "line":
        return build("gr_line", at("start"), at("end"))
    if kind == "arc":
        return build("gr_arc", at("start"), at("mid"), at("end"))
    if kind == "circle":
        return build("gr_circle", at("center"), at("end"))
    if kind in ("poly", "curve", "rect"):
        if kind == "rect":
            (ax, ay), (bx, by) = point_of(item, "start"), point_of(item, "end")
            local = [(ax, ay), (bx, ay), (bx, by), (ax, by)]
        else:
            local = points_of(item)
        corners = [to_board(part, p) for p in local]
        head = "gr_curve" if kind == "curve" else "gr_poly"
        return build(head, build("pts", *(build("xy", x, y) for x, y in corners)))
    return None


def edge_items(board: BoardDoc) -> list[Node]:
    items = [n for n in board.graphics() if n.value_of("layer") == "Edge.Cuts"]
    for part in board.footprints():
        for item in part.nodes():
            if item.head.startswith("fp_") and item.value_of("layer") == "Edge.Cuts":
                moved = _moved(part, item)
                if moved is not None:
                    items.append(moved)
    return items


@dataclass
class Extent:
    width_mm: float
    height_mm: float
    area_mm2: float
    outline_closed: bool
    warnings: list[str] = field(default_factory=list[str])


def board_extent(board: BoardDoc) -> Extent:
    items = edge_items(board)
    if not items:
        return Extent(0.0, 0.0, 0.0, False, ["no_outline"])
    box = Box.union(Box.around(shape_points(n)) for n in items)
    assert box is not None
    width, height = box.x_max - box.x_min, box.y_max - box.y_min
    outline = classify_outline(items)
    loops: list[list[Point]] = []
    for loop in outline.loops:
        try:
            loops.append(loop_points(loop, FLAT_MM))
        except (StopIteration, ValueError):
            continue
    if not loops:
        return Extent(width, height, width * height, False, ["outline_not_closed"])
    areas = sorted((abs(polygon_area(points)) for points in loops), reverse=True)
    outer, *holes = areas
    return Extent(width, height, max(outer - sum(holes), 0.0), True)


# A-EXP-15 ---------------------------------------------------------------------------------------


@dataclass
class Prices:
    pcb: float
    smt: float
    components: float
    warnings: list[str] = field(default_factory=list[str])


def price(fab: str, layers: int, n: int, q: int, area_mm2: float) -> Prices:
    extra = max(q - 5, 0)
    if fab == "jlcpcb":
        if layers <= 2:
            base, step = 2.0, 0.4
        elif layers in (4, 6):
            base, step = (7.0, 1.4) if layers == 4 else (15.0, 3.0)
        else:
            base, step = 30.0, 5.0
        smt = 0.0 if n == 0 else 8.0 + 0.003 * n * q
        return Prices(base + step * extra, smt, 0.05 * n * q)
    if fab == "pcbway":
        if layers <= 2:
            pcb = 5.0 + 0.5 * extra
        elif layers == 4:
            pcb = 12.0 + 2.0 * extra
        else:
            pcb = 25.0 + 4.0 * extra
        return Prices(pcb, 0.005 * n * q, 0.08 * n * q)
    if fab == "oshpark":
        sets = math.ceil(q / 3)
        square_inches = area_mm2 / MM2_PER_IN2
        warnings: list[str] = []
        if layers <= 2:
            rate = 5.0
        else:
            rate = 10.0
            if layers != 4:
                warnings.append("unsupported_layer_count")
        return Prices(rate * square_inches * sets, 0.0, 0.0, warnings)
    return Prices(10.0 + 2.0 * extra, 0.0, 0.0)


def cents(value: float) -> float:
    return float(Decimal(repr(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# The tool ---------------------------------------------------------------------------------------


class CostInput(ToolInput):
    board: str = Field(description="The .kicad_pcb.")
    fab_house: str | None = Field(
        None, description="jlcpcb, pcbway, oshpark or generic. Default: the project's choice."
    )
    quantity: int = Field(5, description="Boards, at least 1.")
    layers: int | None = Field(
        None, description="Copper layers: 1, or an even number up to 32. Default: the board's."
    )


class BoardFacts(Record):
    width_mm: float
    height_mm: float
    area_mm2: float
    outline_closed: bool
    copper_layers: int
    board_copper_layers: int
    footprint_count: int


class CostFigures(Record):
    currency: str = "USD"
    pcb_fabrication: float
    smt_assembly: float
    components: float
    total: float
    per_board: float


class CostOutput(ToolOutput):
    fab_house: str
    fab_house_source: str
    quantity: int
    board: BoardFacts
    cost: CostFigures
    model_version: int = MODEL_VERSION
    notes: list[str]
    disclaimer: str


async def estimate_cost(args: CostInput, ctx: ToolContext) -> CostOutput:
    if args.quantity < 1:
        raise invalid("quantity", "quantity must be at least 1.", "out_of_range")
    if args.layers is not None and not (
        args.layers == 1 or (2 <= args.layers <= 32 and args.layers % 2 == 0)
    ):
        raise invalid("layers", "layers must be 1 or an even number up to 32.", "out_of_range")
    path = input_path(args.board, "board", ".kicad_pcb", ctx.settings)
    fab, source = resolve_fab_house(args.fab_house, path, ctx)
    board = BoardDoc.parse(read_bytes(path), file_revision, path=str(path))
    own_layers = len(board.layers.copper)
    layers = args.layers or own_layers
    if layers != own_layers:
        ctx.warn(
            "layers_differ_from_board",
            f"Priced for {layers} copper layers; the board has {own_layers}.",
        )
    extent = board_extent(board)
    for code in extent.warnings:
        message = {
            "no_outline": "The board has no Edge.Cuts outline, so its size is 0 x 0.",
            "outline_not_closed": "The outline is not closed, so its bounding box gives the area.",
        }[code]
        ctx.warn(code, message)
    count = len(board.footprints())
    prices = price(fab, layers, count, args.quantity, extent.area_mm2)
    for code in prices.warnings:
        ctx.warn(code, f"oshpark has no {layers}-layer service; the 4-layer rate was used.")
    total = prices.pcb + prices.smt + prices.components
    return CostOutput(
        fab_house=fab,
        fab_house_source=source,
        quantity=args.quantity,
        board=BoardFacts(
            width_mm=round(extent.width_mm, 4),
            height_mm=round(extent.height_mm, 4),
            area_mm2=round(extent.area_mm2, 2),
            outline_closed=extent.outline_closed,
            copper_layers=layers,
            board_copper_layers=own_layers,
            footprint_count=count,
        ),
        cost=CostFigures(
            pcb_fabrication=cents(prices.pcb),
            smt_assembly=cents(prices.smt),
            components=cents(prices.components),
            total=cents(total),
            per_board=cents(total / args.quantity),
        ),
        notes=NOTES,
        disclaimer=DISCLAIMER,
    )
