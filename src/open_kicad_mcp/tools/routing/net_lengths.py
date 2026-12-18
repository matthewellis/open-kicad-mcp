# SPDX-License-Identifier: Apache-2.0
"""get_net_lengths: the Net Inspector as data (A-INV-RTE-05)."""

from __future__ import annotations

import csv
import heapq
import io
from collections import Counter, defaultdict
from fnmatch import fnmatchcase
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, read_board
from open_kicad_mcp.kicad.board.connectivity import CopperGraph, Island, Part
from open_kicad_mcp.kicad.board.contact import Copper, via_span
from open_kicad_mcp.kicad.board.items import Facts, point_of
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput
from open_kicad_mcp.kicad.board.stackup import general_thickness, read_stackup
from open_kicad_mcp.kicad.export import output_path
from open_kicad_mcp.kicad.netclasses import NetClasses
from open_kicad_mcp.kicad.safety import atomic_write
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .common import Row, bad, length_of
from .stack_delay import Layers, delay, outermost


class PadRef(ToolInput):
    reference: str
    pad: str


class FromTo(ToolInput):
    from_: Annotated[PadRef, Field(alias="from")]
    to: PadRef


class GetNetLengthsInput(BoardReadInput):
    nets: list[str] | None = None
    netclasses: list[str] | None = None
    pattern: Annotated[str | None, Field(description="Net names to match, with * and ?.")] = None
    per_layer: bool = True
    include_die_length: Annotated[bool, Field(description="Add the pads' pad-to-die length.")] = (
        True
    )
    include_via_length: Annotated[
        bool, Field(description="Add via barrels between the layers that are used.")
    ] = True
    delay: Annotated[bool, Field(description="Work out propagation delays.")] = True
    from_to: Annotated[
        list[FromTo] | None, Field(description="Length along the copper between two pads.")
    ] = None
    output: Annotated[str | None, Field(description="Also write the table as CSV here.")] = None


class NetLength(Record):
    net: str
    netclass: str | None
    pad_count: int
    via_count: int
    track_length: float
    per_layer: dict[str, float] | None
    via_length: float | None
    die_length: float | None
    total_length: float
    delay_ps: float | None
    delay_source: Literal["profile", "stackup", "none"]
    unrouted: Annotated[bool, Field(description="Some pads of the net are not joined by copper.")]


class PathLength(Record):
    from_: Annotated[Row, Field(alias="from")]
    to: Row
    length: float | None
    delay_ps: float | None
    path_found: bool


class GetNetLengthsOutput(BoardReadOutput):
    nets: list[NetLength]
    from_to: list[PathLength]
    units: Literal["mm"] = "mm"
    output: str | None = None


def _die(part: Copper) -> float:
    return float(part.node.value_of("die_length") or 0)


class Measure:
    """Lengths of the board's copper, worked out once."""

    def __init__(self, board: BoardDoc, ctx: ToolContext) -> None:
        self.board = board
        self.graph = CopperGraph(board)
        self.order = board.layers.copper
        self.layers = Layers.of(read_stackup(board.root))
        self.thickness = general_thickness(board.root) or 1.6
        self.ctx = ctx
        self.assumed = False

    def track(self, part: Copper) -> float:
        if part.kind not in ("track", "arc"):
            return 0.0
        # Only the ends matter: reading all the facts looks the net up in the board's table.
        node = part.node
        ends: Facts = {"start": point_of(node, "start"), "end": point_of(node, "end")}
        if node.head == "arc":
            ends["mid"] = point_of(node, "mid")
        return length_of(ends)

    def via(self, part: Copper) -> float:
        """The barrel between the outermost layers that the via's net uses there."""
        span = set(via_span(part.node, self.order))
        used = {
            layer
            for other in self.graph.neighbours(part)
            for layer in ([other.layer] if isinstance(other, Island) else other.shapes)
            if layer in span
        }
        ends = outermost(sorted(used), self.order)
        if ends is None:
            return 0.0
        if self.layers is not None and (found := self.layers.span(*ends)) is not None:
            return found
        self.assumed = True
        a, b = (self.order.index(e) for e in ends)
        return round(self.thickness * (b - a) / max(1, len(self.order) - 1), 6)

    def via_delay(self, part: Copper, length: float) -> float | None:
        if self.layers is None:
            return None
        span = via_span(part.node, self.order)
        er = self.layers.epsilon(span[0], span[-1])
        return None if er is None else length * delay(er)

    def weight(self, part: Part) -> float:
        if isinstance(part, Island):
            return 0.0
        return self.via(part) if part.kind == "via" else self.track(part)


def _select(
    args: GetNetLengthsInput, board: BoardDoc, classes: NetClasses, ctx: ToolContext
) -> list[str]:
    names = sorted(board.net_names())
    chosen = set(names) if not (args.nets or args.netclasses or args.pattern) else set()
    for name in args.nets or ():
        chosen.add(resolve_net(board, name, ctx.warn, field="nets"))
    for netclass in args.netclasses or ():
        if classes.get(netclass) is None:
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"There is no net class {netclass}.",
                what="netclass",
                name=netclass,
            )
        chosen |= {n for n in names if netclass in (classes.effective_name(n) or "").split(",")}
    if args.pattern:
        chosen |= {n for n in names if fnmatchcase(n, args.pattern.replace("[", "[[]"))}
    return [n for n in names if n in chosen]


def _net_row(
    measure: Measure, net: str, parts: list[Copper], args: GetNetLengthsInput, classes: NetClasses
) -> NetLength:
    per_layer: dict[str, float] = defaultdict(float)
    track_delay, known = 0.0, measure.layers is not None and args.delay
    widths: dict[str, Counter[float]] = defaultdict(Counter)
    for part in parts:
        if part.kind in ("track", "arc"):
            (layer,) = part.shapes
            length = measure.track(part)
            per_layer[layer] += length
            width = float(part.node.value_of("width") or 0.25)
            if known and measure.layers is not None:
                rate = measure.layers.delay_per_mm(layer, width)
                if rate is None:
                    known = False
                else:
                    track_delay += length * rate
            widths[layer][width] += 1
    vias = [p for p in parts if p.kind == "via"]
    pads = [p for p in parts if p.kind == "pad"]
    via_length = sum(measure.via(v) for v in vias) if args.include_via_length else None
    die = sum(_die(p) for p in pads) if args.include_die_length else None
    track = round(sum(per_layer.values()), 6)
    total = track + (via_length or 0) + (die or 0)
    delay_ps = None
    if known:
        via_delays = [measure.via_delay(v, measure.via(v)) for v in vias] if via_length else []
        if None not in via_delays:
            delay_ps = round(track_delay + sum(d or 0 for d in via_delays), 3)
    return NetLength(
        net=net,
        netclass=classes.effective_name(net),
        pad_count=len(pads),
        via_count=len(vias),
        track_length=track,
        per_layer={k: round(v, 6) for k, v in per_layer.items()} if args.per_layer else None,
        via_length=None if via_length is None else round(via_length, 6),
        die_length=None if die is None else round(die, 6),
        total_length=round(total, 6),
        delay_ps=delay_ps,
        delay_source="stackup" if delay_ps is not None else "none",
        unrouted=_unrouted(measure, pads),
    )


def _unrouted(measure: Measure, pads: list[Copper]) -> bool:
    if len(pads) < 2:
        return False
    reached = {id(p) for p in measure.graph.walk([pads[0]])}
    return any(id(p) not in reached for p in pads[1:])


def _pad(measure: Measure, ref: PadRef) -> Copper:
    for part in measure.graph.map.items:
        if part.pad is not None and (part.pad.reference, part.pad.number) == (
            ref.reference,
            ref.pad,
        ):
            return part
    raise OkmError(
        ErrorKind.NOT_FOUND,
        f"There is no pad {ref.reference}.{ref.pad}.",
        what="pad",
        name=f"{ref.reference}.{ref.pad}",
    )


def _path(measure: Measure, pair: FromTo, include_die: bool) -> PathLength:
    """The shortest way along the copper, each item counted whole."""
    start, end = _pad(measure, pair.from_), _pad(measure, pair.to)
    best: dict[int, float] = {id(start): 0.0}
    queue: list[tuple[float, int, Part]] = [(0.0, 0, start)]
    count = 1
    found = None
    while queue:
        cost, _, part = heapq.heappop(queue)
        if part is end:
            found = cost
            break
        if cost > best.get(id(part), float("inf")):
            continue
        for other in measure.graph.neighbours(part):
            new = cost + measure.weight(other)
            if new < best.get(id(other), float("inf")):
                best[id(other)] = new
                heapq.heappush(queue, (new, count, other))
                count += 1
    if found is not None and include_die:
        found += _die(start) + _die(end)
    return PathLength.model_validate(
        {
            "from": pair.from_.model_dump(),
            "to": pair.to.model_dump(),
            "length": None if found is None else round(found, 6),
            "delay_ps": None,
            "path_found": found is not None,
        }
    )


_COLUMNS = ("net", "netclass", "pad_count", "via_count", "track_length", "via_length")
_COLUMNS += ("die_length", "total_length", "delay_ps", "delay_source", "unrouted")


async def get_net_lengths(args: GetNetLengthsInput, ctx: ToolContext) -> GetNetLengthsOutput:
    target = None if args.output is None else output_path(args.output, ctx.settings)
    if target is not None and target.suffix.lower() != ".csv":
        raise bad("output", "unsupported_extension", "The output must be a .csv file.")
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    classes = NetClasses.of_board(read.path)
    measure = Measure(board, ctx)
    by_net: dict[str | None, list[Copper]] = defaultdict(list)
    for part in measure.graph.map.items:
        by_net[part.net].append(part)
    rows = [
        _net_row(measure, net, by_net[net], args, classes)
        for net in _select(args, board, classes, ctx)
    ]
    paths = [_path(measure, pair, args.include_die_length) for pair in args.from_to or ()]
    if measure.assumed:
        ctx.warn(
            "stackup_assumed",
            "The board has no usable stackup, so via lengths share out the board thickness.",
        )
    written = None
    if target is not None:
        text = io.StringIO()
        out = csv.writer(text)
        out.writerow(_COLUMNS)
        for row in rows:
            out.writerow([getattr(row, name) for name in _COLUMNS])
        atomic_write(target, text.getvalue().encode())
        written = str(target)
    return GetNetLengthsOutput(nets=rows, from_to=paths, output=written, **read.fields())
