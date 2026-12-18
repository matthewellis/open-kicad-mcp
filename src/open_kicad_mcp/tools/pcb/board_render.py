# SPDX-License-Identifier: Apache-2.0
"""``render_board``."""

from __future__ import annotations

import base64
import difflib
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp import types
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board import BoardDoc, is_copper, read_board
from open_kicad_mcp.kicad.board.render import (
    BACKGROUND,
    MODEL_FILTERS,
    Renderer,
    finish,
    rasterise,
)
from open_kicad_mcp.kicad.board.schemas import BoardReadInput, BoardReadOutput, Millimetres
from open_kicad_mcp.kicad.cli import CliRunner
from open_kicad_mcp.kicad.safety import atomic_write
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.settings import resolve_path
from open_kicad_mcp.toolsets import ToolInput

DEFAULT_LAYERS = ["F.Cu", "B.Cu", "F.SilkS", "B.SilkS", "Edge.Cuts"]
#: Pictures in a result go into the client's context, so they are kept small.
INLINE_BYTES = 1_000_000
_3D_ONLY = ("camera", "quality", "preset", "use_board_stackup_colors", "lights", "floor")
Intensity = Annotated[float | None, Field(ge=0, le=1)]


class Pan(ToolInput):
    x: Millimetres = 0
    y: Millimetres = 0


class Vector(Pan):
    z: Millimetres = 0


class Camera(ToolInput):
    zoom: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 1
    pan: Annotated[Pan, Field(description="In the units of KiCad's 3D viewer.")] = Pan()
    rotate: Annotated[Vector, Field(description="Degrees about each axis.")] = Vector()
    pivot: Annotated[Vector, Field(description="mm from the board's centre.")] = Vector()
    perspective: bool = False


class Lights(ToolInput):
    top: Intensity = None
    bottom: Intensity = None
    side: Intensity = None
    camera: Intensity = None
    side_elevation: Annotated[float | None, Field(ge=0, le=90)] = None


class Background(ToolInput):
    top: Annotated[str, Field(description="A colour name or #RRGGBB.")]
    bottom: str


class ModelFilters(ToolInput):
    """Which 3D models to show."""

    dnp: bool = True
    tht: bool = True
    smd: bool = True
    not_in_pos: bool = True
    virtual: bool = True


class RenderBoardInput(BoardReadInput):
    view: Literal[
        "2d", "3d_top", "3d_bottom", "3d_front", "3d_back", "3d_left", "3d_right", "3d_custom"
    ] = "2d"
    layers: Annotated[
        list[str] | None,
        Field(min_length=1, description=f"2d only. Default: {', '.join(DEFAULT_LAYERS)}."),
    ] = None
    format: Annotated[
        Literal["png", "svg", "jpg"], Field(description="svg is only for the 2d view.")
    ] = "png"
    width: Annotated[int, Field(description="Pixels; kept between 100 and 4000.")] = 1600
    height: Annotated[int, Field(description="Pixels; kept between 100 and 4000.")] = 1200
    output: Annotated[
        str | None, Field(description="Write this new file instead of returning the picture.")
    ] = None
    camera: Annotated[Camera | None, Field(description="For view 3d_custom.")] = None
    quality: Literal["basic", "high", "user"] = "basic"
    preset: Annotated[
        str | None,
        Field(
            min_length=1,
            description="follow_plot_settings, follow_pcb_editor, or a preset saved in KiCad.",
        ),
    ] = None
    use_board_stackup_colors: bool = True
    lights: Lights | None = None
    floor: bool = False
    background: Literal["transparent"] | Background | None = None
    model_filters: ModelFilters | None = None
    highlight_nets: Annotated[
        list[str] | None, Field(min_length=1, description="2d only: dim everything else.")
    ] = None
    variant: Annotated[str | None, Field(min_length=1)] = None


class RenderBoardOutput(BoardReadOutput):
    view: str
    format: str
    width: Annotated[int | None, Field(description="Pixels; null for svg.")]
    height: int | None
    layers: list[str] | None
    highlight_nets: list[str] | None
    output: str | None
    render_options: Annotated[list[str] | None, Field(description="3d: kicad-cli options used.")]


def _bad(field: str, reason: str, message: str, **more: Any) -> OkmError:
    return OkmError(ErrorKind.INVALID_ARGUMENT, message, field=field, reason=reason, **more)


def _check(args: RenderBoardInput) -> None:
    flat = args.view == "2d"
    wrong = (*_3D_ONLY, "model_filters") if flat else ("layers", "highlight_nets")
    for name in wrong:
        if getattr(args, name) != RenderBoardInput.model_fields[name].default:
            raise _bad(name, "property_not_applicable", f"{name} does not apply to {args.view}.")
    if args.camera is not None and args.view != "3d_custom":
        raise _bad("camera", "property_not_applicable", "camera needs the view 3d_custom.")
    if args.format == "svg" and not flat:
        raise _bad("format", "svg_is_2d_only", "A 3D view cannot be an SVG.")
    if args.format == "svg" and args.background is not None:
        raise _bad("background", "property_not_applicable", "An SVG has no background here.")


def _output(args: RenderBoardInput, ctx: ToolContext) -> Path | None:
    if args.output is None:
        return None
    path = resolve_path(args.output, ctx.settings)
    suffixes = (".jpg", ".jpeg") if args.format == "jpg" else (f".{args.format}",)
    if path.suffix.lower() not in suffixes:
        raise _bad("output", "extension", f"The output file must end in {suffixes[0]}.")
    if path.exists():
        raise OkmError(
            ErrorKind.CONFLICT, f"{path.name} exists already.", reason="exists", paths=[str(path)]
        )
    return path


def _runner(ctx: ToolContext) -> CliRunner:
    try:
        return ctx.kicad.cli_runner()
    except OkmError as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"A picture needs kicad-cli. {exc.message}",
            reason="kicad_cli_not_found",
            tool="kicad-cli",
            hint=exc.hint or "Install KiCad, or set kicad_cli in the server's settings.",
        ) from exc


def _layers(args: RenderBoardInput, board: BoardDoc) -> list[str]:
    if args.layers is None:
        return [name for name in DEFAULT_LAYERS if name in board.layers]
    return list(dict.fromkeys(board.layers.resolve(name, field="layers") for name in args.layers))


def _check_nets(nets: list[str], layers: list[str], board: BoardDoc) -> None:
    known = board.net_names()
    for net in nets:
        if net not in known:
            raise _bad(
                "highlight_nets",
                "unknown_net",
                f"The board has no net {net!r}.",
                suggestions=difflib.get_close_matches(net, sorted(known), cutoff=0.4),
            )
    if not any(map(is_copper, layers)):
        raise _bad("layers", "no_copper_layer", "Highlighting nets needs a copper layer.")


def _options(args: RenderBoardInput) -> dict[str, str | bool]:
    custom = args.view == "3d_custom"
    options: dict[str, str | bool] = {
        "side": "top" if custom else args.view.removeprefix("3d_"),
        "quality": args.quality,
        "use-board-stackup-colors": args.use_board_stackup_colors,
        "floor": args.floor,
    }
    if args.preset is not None:
        options["preset"] = args.preset
    if (camera := args.camera) is not None:
        turn, pivot = camera.rotate, camera.pivot
        options |= {
            "zoom": f"{camera.zoom:g}",
            "pan": f"{camera.pan.x:g},{camera.pan.y:g},0",
            "rotate": f"{turn.x:g},{turn.y:g},{turn.z:g}",
            "pivot": f"{pivot.x / 10:g},{pivot.y / 10:g},{pivot.z / 10:g}",  # cm
            "perspective": camera.perspective,
        }
    if args.lights is not None:
        for name, value in args.lights.model_dump(exclude_none=True).items():
            options["light-" + name.replace("_", "-")] = f"{value:g}"
    return options


async def render_board(args: RenderBoardInput, ctx: ToolContext) -> RenderBoardOutput:
    _check(args)
    output, runner = _output(args, ctx), _runner(ctx)
    read = await read_board(ctx, args.board, args.board_source)
    renderer = Renderer(runner, read.path, read.board, live=read.live is not None)
    if args.variant is not None:
        await renderer.use_variant(args.variant)
    box = min(max(args.width, 100), 4000), min(max(args.height, 100), 4000)
    layers = options = None
    size: tuple[int, int] | None = None
    background = BACKGROUND if args.view == "2d" else None
    colours = (background, background) if background else None
    if args.background is not None:
        chosen = args.background
        colours = None if chosen == "transparent" else (chosen.top, chosen.bottom)
    if args.view == "2d":
        layers = _layers(args, read.board)
        if args.highlight_nets:
            _check_nets(args.highlight_nets, layers, read.board)
        svg = await renderer.plot(layers, args.highlight_nets or ())
        picture = svg.encode() if args.format == "svg" else rasterise(svg, box)
    else:
        if args.preset not in (None, "follow_plot_settings", "follow_pcb_editor"):
            ctx.warn(
                "preset_not_checked",
                "kicad-cli uses its default colours, without saying so, when it does not know a "
                "preset.",
            )
        filters = args.model_filters or ModelFilters()
        hidden = [name for name in MODEL_FILTERS if not getattr(filters, name)]
        picture, options = await renderer.render(_options(args), box, hidden)
    if args.format != "svg":
        limit = INLINE_BYTES if output is None else None
        picture, size, smaller = finish(picture, args.format, colours, limit)
        if smaller:
            ctx.warn(
                "image_scaled_down",
                f"The picture was scaled down to {size[0]} x {size[1]} to keep it under "
                f"{INLINE_BYTES // 1000} kB. Pass output to get a file in full size.",
            )
    if output is not None:
        atomic_write(output, picture, must_not_exist=True)
    else:
        ctx.content.append(_block(picture, args.format))
    return RenderBoardOutput(
        view=args.view,
        format=args.format,
        width=size[0] if size else None,
        height=size[1] if size else None,
        layers=layers,
        highlight_nets=args.highlight_nets,
        output=str(output) if output else None,
        render_options=options,
        **read.fields(),
    )


def _block(picture: bytes, kind: str) -> types.ContentBlock:
    if kind == "svg":
        if len(picture) > INLINE_BYTES:
            raise _bad(
                "format",
                "svg_too_large",
                f"The SVG has {len(picture) // 1000} kB, which is too much to return.",
                hint="Pass output to write it to a file, choose fewer layers, or ask for png.",
            )
        return types.TextContent(type="text", text=picture.decode())
    data = base64.b64encode(picture).decode()
    return types.ImageContent(
        type="image", data=data, mime_type="image/jpeg" if kind == "jpg" else "image/png"
    )
