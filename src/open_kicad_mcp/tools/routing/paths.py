# SPDX-License-Identifier: Apache-2.0
"""route_path: whole routes, as point lists with layer changes, for one or more nets in one edit.

A route is a polyline. Each point after the first may name a copper layer: the track continues on
that layer from there, and a through via is added at the point when the layer changes. Every
route of the call is planned first and the board is written once, so a refused route leaves the
board as it was. Each segment and via gets the same checks as ``route_trace`` and ``add_via``.
"""

from __future__ import annotations

import math
from typing import Annotated

from pydantic import Field

from open_kicad_mcp.errors import OkmError
from open_kicad_mcp.kicad.board import BoardEdit, Facts
from open_kicad_mcp.kicad.board.access import board_path
from open_kicad_mcp.kicad.board.contact import refuse_contact
from open_kicad_mcp.kicad.board.routing import copper_layer, create, resolve_net
from open_kicad_mcp.kicad.board.schemas import BoardEditInput, BoardEditOutput, PositiveMm
from open_kicad_mcp.kicad.netclasses import NetClasses, Size, pick_size, size_source
from open_kicad_mcp.kicad.sexpr import Node
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

from .common import bad, carry_out
from .tracks import NetName, Width, check_path
from .vias import _check_drill  # pyright: ignore[reportPrivateUsage]

MAX_ROUTES = 200
MAX_POINTS = 500
MAX_SEGMENTS = 2000
Point = tuple[float, float]


class PathPoint(Record):
    x: Annotated[float, Field(allow_inf_nan=False, description="mm.")]
    y: Annotated[float, Field(allow_inf_nan=False, description="mm.")]
    layer: Annotated[
        str | None,
        Field(
            description="Continue on this copper layer from this point; a through via is added "
            "here when it differs from the layer so far. Not allowed on the first point."
        ),
    ] = None


class PathVia(Record):
    diameter: Annotated[PositiveMm | None, Field(description="mm. Default: net class.")] = None
    drill: Annotated[PositiveMm | None, Field(description="mm. Default: net class.")] = None


class Route(Record):
    net: NetName
    layer: Annotated[str, Field(description="The copper layer the route starts on, such as F.Cu.")]
    points: Annotated[
        list[PathPoint],
        Field(min_length=2, max_length=MAX_POINTS, description="The path from start to end, mm."),
    ]
    width: Width = None
    via: Annotated[PathVia | None, Field(description="Size of the vias at layer changes.")] = None


class RoutePathInput(BoardEditInput):
    routes: Annotated[
        list[Route],
        Field(min_length=1, max_length=MAX_ROUTES, description="Routes, for one or more nets."),
    ]
    locked: bool = False
    dry_run: Annotated[
        bool, Field(description="Check every route and report what would be added; write nothing.")
    ] = False


class RouteSummary(Record):
    net: str
    tracks: int
    vias: int
    length: Annotated[float, Field(description="Total track length, mm.")]
    layers: list[str]
    size_source: str
    track_uuids: list[str]
    via_uuids: list[str]


class RoutePathOutput(BoardEditOutput):
    routes: list[RouteSummary]
    tracks_added: int
    vias_added: int
    dry_run: bool


class _Planned:
    def __init__(self, net: str) -> None:
        self.net = net
        self.tracks: list[Node] = []
        self.vias: list[Node] = []
        self.length = 0.0
        self.layers: list[str] = []
        self.sizes: list[Size] = []


def _check_shape(args: RoutePathInput) -> None:
    """What can be refused before the board is read."""
    segments = sum(len(route.points) - 1 for route in args.routes)
    if segments > MAX_SEGMENTS:
        raise bad(
            "routes",
            "too_many_segments",
            f"{segments} segments in one call; the limit is {MAX_SEGMENTS}. Split the routes.",
        )
    for index, route in enumerate(args.routes):
        if route.points[0].layer is not None:
            raise bad(
                f"routes[{index}].points[0].layer",
                "layer_on_first_point",
                "The first point is on the route's layer; give `layer` on the route instead.",
            )
        for at in range(1, len(route.points)):
            a, b = route.points[at - 1], route.points[at]
            if (a.x, a.y) == (b.x, b.y) and b.layer is None:
                raise bad(
                    f"routes[{index}].points[{at}]",
                    "zero_length",
                    "Two points in a row are the same and change no layer; remove one.",
                )


def _pointed(exc: OkmError, field: str) -> OkmError:
    """The same refusal, naming the route and point it came from."""
    exc.fields["field"] = field
    return exc


async def route_path(args: RoutePathInput, ctx: ToolContext) -> RoutePathOutput:
    _check_shape(args)
    classes = NetClasses.of_board(board_path(ctx, args.board))

    def plan(edit: BoardEdit) -> list[_Planned]:
        board = edit.board
        planned: list[_Planned] = []
        for index, route in enumerate(args.routes):
            where = f"routes[{index}]"
            net = resolve_net(board, route.net, ctx.warn, field=f"{where}.net")
            done = _Planned(net)
            width = pick_size(classes, net, "track_width", route.width)
            done.sizes.append(width)
            layer = copper_layer(board, route.layer, field=f"{where}.layer")
            done.layers.append(layer)
            for at in range(1, len(route.points)):
                before, point = route.points[at - 1], route.points[at]
                start, end = (before.x, before.y), (point.x, point.y)
                if start != end:
                    shape: Facts = {"start": start, "end": end}
                    try:
                        check_path(shape)
                    except OkmError as exc:
                        raise _pointed(exc, f"{where}.points[{at}]") from None
                    facts = {**shape, "net": net, "layer": layer, "width": width.value}
                    done.tracks.append(
                        create(edit, "track", {**facts, "locked": args.locked}, ctx.warn)
                    )
                    done.length += math.dist(start, end)
                if point.layer is None:
                    continue
                new = copper_layer(board, point.layer, field=f"{where}.points[{at}].layer")
                if new != layer:
                    via = _via(edit, classes, route, net, end, args.locked, done, ctx)
                    done.vias.append(via)
                    layer = new
                    if layer not in done.layers:
                        done.layers.append(layer)
            planned.append(done)
        added = [node for done in planned for node in (*done.tracks, *done.vias)]
        refuse_contact(board, added, "route_path")
        return planned

    result = await carry_out(ctx, args, plan, "route_path", dry_run=args.dry_run)
    summaries = [
        RouteSummary(
            net=done.net,
            tracks=len(done.tracks),
            vias=len(done.vias),
            length=round(done.length, 6),
            layers=done.layers,
            size_source=size_source(done.sizes),
            track_uuids=[str(result.row(node).get("uuid") or "") for node in done.tracks],
            via_uuids=[str(result.row(node).get("uuid") or "") for node in done.vias],
        )
        for done in result.value
    ]
    return RoutePathOutput(
        routes=summaries,
        tracks_added=sum(s.tracks for s in summaries),
        vias_added=sum(s.vias for s in summaries),
        dry_run=args.dry_run,
        **result.fields,
    )


def _via(
    edit: BoardEdit,
    classes: NetClasses,
    route: Route,
    net: str,
    position: Point,
    locked: bool,
    done: _Planned,
    ctx: ToolContext,
) -> Node:
    sizes = route.via or PathVia()
    diameter = pick_size(classes, net, "via_diameter", sizes.diameter)
    drill = pick_size(classes, net, "via_drill", sizes.drill)
    done.sizes += [diameter, drill]
    facts: Facts = {
        "position": position,
        "diameter": diameter.value,
        "drill": drill.value,
        "start_layer": "F.Cu",
        "end_layer": "B.Cu",
        "via_type": "through",
        "net": net,
        "free": False,
        "locked": locked,
        "unconnected_layer_removal": "keep_all",
    }
    _check_drill(facts)
    return create(edit, "via", facts, ctx.warn)
