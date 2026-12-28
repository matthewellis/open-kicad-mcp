# SPDX-License-Identifier: Apache-2.0
"""``solve_copper_current``: DC resistance and current density of high-current paths."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad import copper_current as cc
from open_kicad_mcp.kicad.board import read_board
from open_kicad_mcp.kicad.board.current_geometry import (
    NetGeometry,
    board_pads,
    copper_layers,
    net_geometry,
    stack_of,
)
from open_kicad_mcp.kicad.board.routing import resolve_net
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput
from open_kicad_mcp.kicad.board.zones import filled_copy
from open_kicad_mcp.kicad.copper_heatmap import render
from open_kicad_mcp.kicad.export import output_path
from open_kicad_mcp.kicad.safety import atomic_write
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record

#: Cells (grid cells times copper layers) one path may use.
MAX_CELLS = 20_000_000
MAX_CELLS_PYTHON = 1_500_000

LIMITS = [
    "Only zone fills carry current unless include_tracks is true; tracks are left out otherwise.",
    "Solder in mask openings is ignored, so results are pessimistic where it would carry current.",
    "Copper resistivity is taken at 20 °C (1.72e-8 Ω·m); there is no temperature rise.",
    (
        "Each pad is one equipotential node, so crowding inside a pad is not shown, and density "
        "peaks are reported only away from the net's pads."
    ),
    (
        "Vias are thin plated barrels (pi * drill * plating / length); their annular rings and the "
        "copper between layers are not modelled."
    ),
    "Via barrel length is the dielectric between the copper layers it joins.",
    "Results move with grid size: compare runs at the same grid_mm.",
    "The fill is the one stored in the board unless refill_zones is true; it may be stale.",
]

_PAD = re.compile(r"^(?P<ref>[^.\s]+)\.(?P<pad>\S+)$")

PadName = Annotated[
    str,
    Field(description="A pad as REFERENCE.NUMBER, such as Q2.3.", pattern=r"^[^.\s]+\.\S+$"),
]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class CurrentPath(_Closed):
    net: Annotated[str, Field(description="The net whose copper carries the current.")]
    source: PadName
    sink: PadName
    grid_mm: Annotated[
        float, Field(ge=0.05, le=0.5, description="Cell size of the solver's grid, mm.")
    ] = 0.1
    label: Annotated[str | None, Field(max_length=200)] = None


class Region(_Closed):
    x1: float
    y1: float
    x2: float
    y2: float


class HeatmapRequest(_Closed):
    path_index: Annotated[int, Field(ge=0, description="Index into paths.")] = 0
    layer: Annotated[str, Field(description="A copper layer, such as F.Cu.")]
    output: Annotated[str, Field(description="The .png file to write.")]
    region: Annotated[
        Region | None, Field(description="Board area to draw, mm. Default: the whole net.")
    ] = None
    max_a_per_mm: Annotated[
        float | None,
        Field(gt=0, description="Density drawn red, A/mm. Default: the layer's peak."),
    ] = None


class SolveCopperCurrentInput(BoardReadInput):
    paths: Annotated[list[CurrentPath], Field(min_length=1, max_length=32)]
    amps: Annotated[
        float, Field(gt=0, le=100_000, description="Current for density and power figures, A.")
    ] = 30.0
    copper_um: Annotated[
        dict[str, float] | None,
        Field(description="Copper thickness by layer, µm. Default: the board's stackup."),
    ] = None
    dielectric_mm: Annotated[
        list[float] | None,
        Field(
            description="Dielectric between each pair of neighbouring copper layers, top to "
            "bottom, mm; used as via barrel length. Default: the board's stackup."
        ),
    ] = None
    via_plating_um: Annotated[float, Field(gt=0, le=200)] = 20.0
    include_tracks: Annotated[
        bool, Field(description="Let tracks and arcs of the net carry current too.")
    ] = False
    refill_zones: Annotated[
        bool,
        Field(
            description="Refill the zones of a private copy with kicad-cli first. The board "
            "itself, open or saved, is never refilled."
        ),
    ] = False
    heatmap: HeatmapRequest | None = None
    timeout_seconds: Annotated[int, Field(ge=1, le=3600)] = 300


class LayerPeak(Record):
    layer: str
    a_per_mm: Annotated[float, Field(description="Current per mm of copper width.")]
    a_per_mm2: Annotated[float, Field(description="a_per_mm over the copper thickness.")]
    x: float | None
    y: float | None


class PathResult(Record):
    index: int
    label: str | None
    net: str
    source: str
    sink: str
    grid_mm: float
    status: Literal["solved", "timed_out", "skipped"]
    resistance_mohm: float | None = None
    voltage_drop_mv: float | None = None
    power_w: float | None = None
    share: Annotated[
        dict[str, float] | None,
        Field(description="Share of the current that leaves the source in each layer."),
    ] = None
    peaks: list[LayerPeak] | None = None
    cells: int | None = None
    nodes: int | None = None
    vias: Annotated[int | None, Field(description="Vias that join layers in the model.")] = None
    solver: str | None = None
    iterations: int | None = None
    seconds: float | None = None


class StackLayer(Record):
    name: str
    copper_um: float
    source: Literal["argument", "stackup", "default"]


class StackUsed(Record):
    layers: list[StackLayer]
    dielectric_mm: list[float]
    dielectric_source: Literal["argument", "stackup", "default"]
    via_plating_um: float


class HeatmapResult(Record):
    output: str
    path_index: int
    layer: str
    region: Region
    max_a_per_mm: float


class Outcome(Record):
    status: Literal["complete", "partial"]
    requested: int
    completed: int


class SolveCopperCurrentOutput(BoardReadOutput):
    amps: float
    outcome: Outcome
    solver: Literal["scipy", "python"]
    fills: Literal["stored", "refilled_copy"]
    stack: StackUsed
    paths: list[PathResult]
    heatmap: HeatmapResult | None
    limits: list[str]


def _bad(field: str, reason: str, message: str, **details: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **details)


async def solve_copper_current(
    args: SolveCopperCurrentInput, ctx: ToolContext
) -> SolveCopperCurrentOutput:
    deadline = time.monotonic() + args.timeout_seconds
    read = await read_board(ctx, args.board, args.board_source)
    board = read.board
    if args.refill_zones:
        runner = ctx.kicad.cli_runner()
        board = await filled_copy(runner, read.path, board, float(args.timeout_seconds))
    copper = copper_layers(board)
    for name in args.copper_um or {}:
        if name not in copper:
            raise _bad("copper_um", "not_copper", f"{name} is not a copper layer of this board.")
    if any(v <= 0 for v in (args.copper_um or {}).values()):
        raise _bad("copper_um", "not_positive", "Copper thicknesses must be above zero.")
    if args.dielectric_mm is not None and (
        len(args.dielectric_mm) != len(copper) - 1 or any(v < 0 for v in args.dielectric_mm)
    ):
        raise _bad(
            "dielectric_mm",
            "wrong_count",
            f"Give {len(copper) - 1} non-negative thicknesses, one between each pair of the "
            f"board's copper layers ({', '.join(copper)}).",
        )
    choice = stack_of(
        board,
        copper,
        copper_um=args.copper_um,
        dielectric_mm=args.dielectric_mm,
        via_plating_um=args.via_plating_um,
    )
    if defaults := [n for n, s in choice.copper_source.items() if s == "default"]:
        ctx.warn(
            "copper_thickness_default",
            "The board's stackup gives no copper thickness for "
            f"{', '.join(defaults)}, so 35 µm outer and 17.5 µm inner were used. Pass "
            "copper_um to set them.",
        )
    if choice.dielectric_source == "default" and len(copper) > 1:
        ctx.warn(
            "dielectric_default",
            "The board's stackup gives no dielectric thicknesses, so the board thickness was "
            "split evenly between the copper layers for via barrel length. Pass dielectric_mm "
            "to set them.",
        )
    if not cc.HAVE_SCIPY:
        ctx.warn(
            "solver_slow",
            "numpy and scipy are not installed, so a pure-Python solver ran: expect tens of "
            "seconds per path at a 0.1 mm grid. Install the server's 'solver' extra.",
        )
    pads = board_pads(board, copper)
    nets = [_check_path(board, i, path, pads, ctx) for i, path in enumerate(args.paths)]
    heat = args.heatmap
    if heat is not None:
        if heat.path_index >= len(args.paths):
            raise _bad("heatmap.path_index", "out_of_range", "There is no path with that index.")
        if heat.layer not in copper:
            raise _bad("heatmap.layer", "not_copper", f"{heat.layer} is not a copper layer.")
        target = output_path(heat.output, ctx.settings, field="heatmap.output")
        if target.suffix.lower() != ".png":
            raise _bad("heatmap.output", "extension", "The heat map output must end in .png.")
    geometry: dict[tuple[str, float], NetGeometry] = {}
    for i, (path, net) in enumerate(zip(args.paths, nets, strict=True)):
        key = (net, path.grid_mm)
        if key not in geometry:
            geometry[key] = net_geometry(
                board, net, copper, pads, tracks=args.include_tracks, grid_mm=path.grid_mm
            )
        found = geometry[key]
        if not found.copper.fills and not found.copper.tracks:
            raise OkmError(
                ErrorKind.INVALID_ARGUMENT,
                f"Net {net} has no zone fill to carry current"
                + ("." if found.zones else ", and no zone."),
                field=f"paths[{i}].net",
                reason="no_zone_fill",
                hint="Fill the zones (refill_zones: true fills a private copy), or pass "
                "include_tracks: true for a net routed with tracks.",
            )
    _warn_fills(geometry, args, ctx)
    limit = MAX_CELLS if cc.HAVE_SCIPY else MAX_CELLS_PYTHON
    results: list[PathResult] = []
    drawn: HeatmapResult | None = None
    stopped = False
    for i, (path, net) in enumerate(zip(args.paths, nets, strict=True)):
        result = PathResult(
            index=i,
            label=path.label,
            net=net,
            source=path.source,
            sink=path.sink,
            grid_mm=path.grid_mm,
            status="skipped",
        )
        results.append(result)
        if stopped or time.monotonic() > deadline:
            stopped = True
            continue
        found = geometry[net, path.grid_mm].copper
        try:
            mesh, solution, dense = await asyncio.to_thread(
                _solve_one, found, choice.stack, path, args.amps, limit, deadline
            )
        except cc.SolveTimeoutError:
            result.status = "timed_out"
            stopped = True
            continue
        except cc.GeometryError as exc:
            raise _bad(f"paths[{i}]", exc.reason, str(exc), **exc.details) from None
        _fill(result, mesh, solution, dense, args.amps, choice.stack)
        if heat is not None and heat.path_index == i:
            drawn = _draw(heat, found, mesh, dense, result, args.amps, ctx)
    completed = sum(r.status == "solved" for r in results)
    if completed < len(results):
        ctx.warn(
            "timed_out",
            f"Only {completed} of {len(results)} paths were solved within "
            f"{args.timeout_seconds} s. Raise timeout_seconds, coarsen grid_mm, or install the "
            "'solver' extra.",
        )
    if heat is not None and drawn is None:
        ctx.warn("heatmap_not_drawn", "The heat map's path was not solved, so no PNG was written.")
    return SolveCopperCurrentOutput(
        amps=args.amps,
        outcome=Outcome(
            status="complete" if completed == len(results) else "partial",
            requested=len(results),
            completed=completed,
        ),
        solver="scipy" if cc.HAVE_SCIPY else "python",
        fills="refilled_copy" if args.refill_zones else "stored",
        stack=StackUsed(
            layers=[
                StackLayer(name=n, copper_um=t, source=choice.copper_source[n])  # type: ignore[arg-type]
                for n, t in zip(choice.stack.layers, choice.stack.copper_um, strict=True)
            ],
            dielectric_mm=[round(v, 6) for v in choice.stack.gaps_mm],
            dielectric_source=choice.dielectric_source,  # type: ignore[arg-type]
            via_plating_um=args.via_plating_um,
        ),
        paths=results,
        heatmap=drawn,
        limits=LIMITS,
        **read.fields(),
    )


def _check_path(
    board: Any,
    i: int,
    path: CurrentPath,
    pads: dict[str, list[tuple[str | None, Any]]],
    ctx: ToolContext,
) -> str:
    """The path's net, after checking that both pads are on it."""
    net = resolve_net(board, path.net, ctx.warn, field=f"paths[{i}].net")
    if path.source == path.sink:
        raise _bad(f"paths[{i}].sink", "same_pad", "The source and sink are the same pad.")
    for role, name in (("source", path.source), ("sink", path.sink)):
        match = _PAD.match(name)
        assert match is not None  # the schema's pattern
        rows = pads.get(name)
        if not rows:
            reference = match["ref"]
            numbers = sorted({k.split(".", 1)[1] for k in pads if k.split(".", 1)[0] == reference})
            raise OkmError(
                ErrorKind.NOT_FOUND,
                f"The board has no pad {name}.",
                what="pad",
                name=name,
                field=f"paths[{i}].{role}",
                candidates=[f"{reference}.{n}" for n in numbers][:20] or None,
            )
        on = {pad_net for pad_net, _ in rows}
        if net not in on:
            raise _bad(
                f"paths[{i}].{role}",
                "pad_not_on_net",
                f"Pad {name} is on net {', '.join(sorted(n or '(none)' for n in on))}, not {net}.",
                pad_nets=sorted(n or "" for n in on),
            )
    return net


def _warn_fills(
    geometry: dict[tuple[str, float], NetGeometry], args: SolveCopperCurrentInput, ctx: ToolContext
) -> None:
    unfilled: dict[str, dict[str, int]] = {}
    narrow = 0
    for (net, _), found in geometry.items():
        if found.unfilled:
            unfilled[net] = found.unfilled
        narrow = max(narrow, found.narrow_tracks)
    if unfilled:
        said = "; ".join(
            f"{net} on {', '.join(sorted(layers))}" for net, layers in sorted(unfilled.items())
        )
        ctx.warn(
            "zones_not_filled",
            f"Some zones of these nets have no fill, so they carry no current here: {said}. "
            "Fill the zones in KiCad, or pass refill_zones: true to fill a private copy.",
        )
    elif not args.refill_zones:
        ctx.warn(
            "fills_as_stored",
            "The zone fills stored in the board were used. If copper changed since the last "
            "fill, refill first or pass refill_zones: true.",
        )
    if narrow:
        ctx.warn(
            "tracks_under_grid",
            f"{narrow} tracks are narrower than two grid cells, so the grid represents their "
            "width poorly. Use a finer grid_mm for track-carried paths.",
        )


def _solve_one(
    found: cc.NetCopper,
    stack: cc.Stack,
    path: CurrentPath,
    amps: float,
    limit: int,
    deadline: float,
) -> tuple[cc.Mesh, cc.Solution, cc.Density]:
    mesh = cc.build_mesh(
        found, stack, path.grid_mm, terminals=[path.source, path.sink], max_cells=limit
    )
    solution = cc.solve(mesh, path.source, path.sink, deadline=deadline)
    return mesh, solution, cc.density(mesh, solution, amps)


def _fill(
    result: PathResult,
    mesh: cc.Mesh,
    solution: cc.Solution,
    dense: cc.Density,
    amps: float,
    stack: cc.Stack,
) -> None:
    r = solution.resistance_ohm
    thickness = dict(zip(stack.layers, stack.copper_um, strict=True))
    result.status = "solved"
    result.resistance_mohm = round(r * 1e3, 6)
    result.voltage_drop_mv = round(amps * r * 1e3, 4)
    result.power_w = round(amps * amps * r, 4)
    result.share = {name: round(float(v), 4) for name, v in solution.share.items()}
    result.peaks = [
        LayerPeak(
            layer=name,
            a_per_mm=round(float(peak.a_per_mm), 3),
            a_per_mm2=round(float(peak.a_per_mm) / (thickness[name] / 1000), 1),
            x=round(peak.at[0], 3) if peak.at else None,
            y=round(peak.at[1], 3) if peak.at else None,
        )
        for name, peak in dense.peaks.items()
    ]
    result.cells = mesh.cells
    result.nodes = mesh.nodes
    result.vias = mesh.vias_used
    result.solver = solution.solver
    result.iterations = solution.iterations
    result.seconds = round(solution.seconds, 3)


def _draw(
    heat: HeatmapRequest,
    found: cc.NetCopper,
    mesh: cc.Mesh,
    dense: cc.Density,
    result: PathResult,
    amps: float,
    ctx: ToolContext,
) -> HeatmapResult:
    layer = mesh.stack.layers.index(heat.layer)
    vmax = heat.max_a_per_mm or dense.peaks[heat.layer].a_per_mm or 1.0
    ends = {result.source, result.sink}
    outlines = [
        poly for pad in found.pads if pad.key in ends for poly in pad.shapes.get(heat.layer, [])
    ]
    vias = [v.at for v in found.vias if heat.layer in v.layers]
    region = heat.region
    caption = (
        f"{result.label or result.source + ' -> ' + result.sink}  {heat.layer}  "
        f"{result.resistance_mohm:.3f} mOhm at {amps:g} A; red = {vmax:.2f}+ A/mm"
    )
    png, shown = render(
        dense.field[layer],
        mesh.grid,
        region=None if region is None else (region.x1, region.y1, region.x2, region.y2),
        vmax=float(vmax),
        pads=outlines,
        vias=vias,
        caption=caption,
    )
    target = output_path(heat.output, ctx.settings, field="heatmap.output")
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(target, png)
    return HeatmapResult(
        output=str(target),
        path_index=heat.path_index,
        layer=heat.layer,
        region=Region(x1=shown[0], y1=shown[1], x2=shown[2], y2=shown[3]),
        max_a_per_mm=round(float(vmax), 3),
    )
