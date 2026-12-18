# SPDX-License-Identifier: Apache-2.0
"""Pictures of sheets, and comparing them with saved ones."""

from __future__ import annotations

import base64
import hashlib
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp import types
from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.board.geometry import Box
from open_kicad_mcp.kicad.cli import publish_data
from open_kicad_mcp.kicad.export import input_path, output_path
from open_kicad_mcp.kicad.schematic import baseline
from open_kicad_mcp.kicad.schematic.baseline import Baseline
from open_kicad_mcp.kicad.schematic.connectivity import Label, Pin, Wire
from open_kicad_mcp.kicad.schematic.design import DesignTrace
from open_kicad_mcp.kicad.schematic.geometry import meet
from open_kicad_mcp.kicad.schematic.hierarchy import Hierarchy, SheetInstance, find_hierarchy
from open_kicad_mcp.kicad.schematic.nets import DesignNets
from open_kicad_mcp.kicad.schematic.plot import Plot, choose_use, highlight, plot_sheet
from open_kicad_mcp.kicad.schematic.symbols import mm
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolOutput

from ..analysis.common import Region
from ..common import SheetInput
from .common import bad_argument

INLINE_SVG_BYTES = 2 * 1024 * 1024
Width = Annotated[int, Field(ge=64, le=4096)]
InstancePath = Annotated[
    str | None,
    Field(description="Which use of the sheet, as /<root uuid>/<sheet uuid>. Default: the first."),
]
BaselineName = Annotated[
    str | None,
    Field(
        pattern=r"^[A-Za-z0-9._-]{1,64}$", description="Default: the name of the schematic file."
    ),
]


@dataclass(frozen=True)
class _Drawn:
    path: Path
    design: Hierarchy
    use: SheetInstance
    plot: Plot


async def _draw(
    ctx: ToolContext, schematic: str, instance_path: str | None, **options: Any
) -> _Drawn:
    path = input_path(schematic, "schematic", ".kicad_sch", ctx.settings)
    design = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
    use = choose_use(design, path, instance_path)
    try:
        runner = ctx.kicad.cli_runner()
    except OkmError as exc:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"A picture needs kicad-cli. {exc.message}",
            reason="kicad_cli_not_found",
            tool="kicad-cli",
            hint=exc.hint or "Install KiCad, or set kicad_cli in the server's settings.",
        ) from exc
    plot = await plot_sheet(runner, design, use, **options)
    for warning in plot.warnings:
        ctx.warn(warning["code"], warning["message"])
    return _Drawn(path, design, use, plot)


def _image(png: bytes) -> types.ContentBlock:
    return types.ImageContent(
        type="image", data=base64.b64encode(png).decode(), mime_type="image/png"
    )


# render_schematic -------------------------------------------------------------------------------


class RenderInput(SheetInput):
    format: Literal["png", "svg"] = "png"
    width_px: Width = Field(1600, description="For png.")
    height_px: Width | None = Field(
        None, description="For png: fit the picture in this height too. Its shape never changes."
    )
    region: Region | None = Field(None, description="Show only this part of the sheet, in mm.")
    sheet_instance_path: InstancePath = None
    monochrome: bool = False
    theme: str | None = Field(None, min_length=1, description="Name of a KiCad colour theme.")
    background: Literal["white", "transparent"] = Field(
        "white",
        description="For png. white keeps the sheet colour of the theme; transparent leaves "
        "it out.",
    )
    inline: bool = Field(True, description="Return the picture, or the SVG as text.")
    output: str | None = Field(None, description="Write the picture to this file too.")
    highlight_nets: list[str] | None = Field(
        None, min_length=1, description="Draw these nets in one colour and dim the rest."
    )
    highlight_color: str = Field("#ff7f00", pattern=r"^#[0-9A-Fa-f]{6}$")


class PageExtent(Record):
    width: float
    height: float


class HighlightedItem(Record):
    type: Literal["wire", "label", "pin"]
    uuid: str
    text: str | None = None
    reference: str | None = None
    pin: str | None = None


class HighlightedNet(Record):
    net: str
    items: list[HighlightedItem]


class RenderOutput(ToolOutput):
    format: Literal["png", "svg"]
    width_px: int | None
    height_px: int | None
    bytes: int
    path: str | None
    page: PageExtent
    region: Region | None
    sheet_instance_path: str
    renderer: str
    source_revision: str
    highlighted: list[HighlightedNet] | None = None
    unknown_nets: list[str] | None = None


async def render_schematic(args: RenderInput, ctx: ToolContext) -> RenderOutput:
    if args.region is not None and min(args.region.box.width, args.region.box.height) <= 0:
        raise bad_argument("region", "region_empty", "The region has no area.")
    target = _target(args, ctx)
    drawn = await _draw(
        ctx,
        args.schematic,
        args.sheet_instance_path,
        monochrome=args.monochrome,
        theme=args.theme,
        transparent=args.background == "transparent" and args.format == "png",
    )
    if args.theme is not None:
        ctx.warn(
            "theme_not_checked",
            "kicad-cli uses its default colours, without saying so, when it does not know a theme.",
        )
    plot = drawn.plot
    page = PageExtent(width=round(plot.width, 2), height=round(plot.height, 2))
    highlighted = unknown = None
    if args.highlight_nets:
        highlighted, unknown, items = _nets(drawn, args.highlight_nets)
        plot = highlight(plot, items, args.highlight_color)
    if args.region is not None:
        box = args.region.box
        region = Box(mm(box.x_min), mm(box.y_min), mm(box.x_max), mm(box.y_max))
        if not meet(region, Box(0, 0, plot.width, plot.height)):
            raise bad_argument(
                "region",
                "region_off_page",
                f"The region is not on the page, which is {page.width:g} x {page.height:g} mm.",
            )
        plot = plot.cropped(region)
    width = height = None
    if args.format == "png":
        background = "white" if args.background == "white" else None
        data, width, height = plot.png(args.width_px, args.height_px, background)
    else:
        data = plot.svg.encode()
    if args.inline:
        if args.format == "png":
            ctx.content.append(_image(data))
        elif len(data) > INLINE_SVG_BYTES:
            raise bad_argument(
                "inline",
                "svg_too_large",
                f"The SVG has {len(data) // 1024} KiB, which is too much to return.",
                hint="Pass output and set inline to false, or ask for png.",
            )
        else:
            ctx.content.append(types.TextContent(type="text", text=data.decode()))
    if target is None and not args.inline:
        target = _temporary(drawn.path.stem, args.format)
    if target is not None:
        publish_data(data, target)
    return RenderOutput(
        format=args.format,
        width_px=width,
        height_px=height,
        bytes=len(data),
        path=str(target) if target is not None else None,
        page=page,
        region=args.region,
        sheet_instance_path=drawn.use.uuid_path,
        renderer=plot.renderer,
        source_revision=drawn.use.file.revision,
        highlighted=highlighted,
        unknown_nets=unknown,
    )


def _target(args: RenderInput, ctx: ToolContext) -> Path | None:
    if args.output is None:
        return None
    path = output_path(args.output, ctx.settings)
    if path.suffix.lower() != f".{args.format}":
        raise bad_argument("output", "extension", f"The output must end in .{args.format}.")
    return path


def _temporary(stem: str, suffix: str) -> Path:
    """A new file in a private folder that the system clears in time."""
    return Path(tempfile.mkdtemp(prefix="okm-render-")) / f"{stem}.{suffix}"


def _nets(
    drawn: _Drawn, names: list[str]
) -> tuple[list[HighlightedNet], list[str], list[Wire | Label | Pin]]:
    """What the sheet shows of some nets, as traced from the files."""
    nets = DesignNets(DesignTrace(drawn.design))
    found: list[HighlightedNet] = []
    unknown: list[str] = []
    items: list[Wire | Label | Pin] = []
    for name in dict.fromkeys(names):
        try:
            net = nets.resolve(name)
        except OkmError as exc:
            if exc.kind is not ErrorKind.NOT_FOUND:
                raise
            unknown.append(name)
            continue
        here = [p.group for p in net.parts if p.sheet.uuid_path == drawn.use.uuid_path]
        mine = [i for g in here for i in (*g.wires, *g.labels, *g.pins)]
        items += mine
        found.append(HighlightedNet(net=name, items=[_item(drawn, i) for i in mine]))
    return found, unknown, items


def _item(drawn: _Drawn, item: Wire | Label | Pin) -> HighlightedItem:
    if isinstance(item, Wire):
        return HighlightedItem(type="wire", uuid=item.uuid)
    if isinstance(item, Label):
        return HighlightedItem(type="label", uuid=item.uuid, text=item.text)
    reference = item.symbol.reference(drawn.design.project_name, drawn.use.uuid_path)
    return HighlightedItem(
        type="pin", uuid=item.symbol.uuid, reference=reference, pin=item.pin.number
    )


# Baselines --------------------------------------------------------------------------------------


class SetBaselineInput(SheetInput):
    name: BaselineName = None
    width_px: Width = 1600
    sheet_instance_path: InstancePath = None


class SetBaselineOutput(ToolOutput):
    name: str
    baseline_png: str
    baseline_meta: str
    width_px: int
    height_px: int
    png_bytes: int
    source_sha256: str
    renderer: str
    replaced: bool


def _project(design: Hierarchy, path: Path) -> Path:
    return (design.project_file or path).parent


def _sha256(drawn: _Drawn) -> str:
    """Of the file as it was when the sheet was read for this call."""
    return hashlib.sha256(drawn.use.file.document.to_bytes()).hexdigest()


async def set_visual_baseline(args: SetBaselineInput, ctx: ToolContext) -> SetBaselineOutput:
    path = input_path(args.schematic, "schematic", ".kicad_sch", ctx.settings)
    design = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
    name = args.name
    if name is None:
        name = _default_name(path)
        if args.sheet_instance_path is not None:
            use = choose_use(design, path, args.sheet_instance_path)
            name = f"{name[:58]}-{design.uses(path).index(use) + 1}"
    project = _project(design, path)
    files = baseline.baseline_files(project, name, ctx.settings)
    drawn = await _draw(ctx, args.schematic, args.sheet_instance_path)
    png, width, height = drawn.plot.png(args.width_px, None, "white")
    facts = Baseline(
        width=width,
        height=height,
        source_sha256=_sha256(drawn),
        renderer=drawn.plot.renderer,
        sheet=str(path.relative_to(project)) if path.is_relative_to(project) else str(path),
        sheet_instance_path=args.sheet_instance_path,
        created=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    replaced = files[0].exists()
    baseline.save(project, files, png, facts)
    return SetBaselineOutput(
        name=name,
        baseline_png=str(files[0]),
        baseline_meta=str(files[1]),
        width_px=width,
        height_px=height,
        png_bytes=len(png),
        source_sha256=facts.source_sha256,
        renderer=facts.renderer,
        replaced=replaced,
    )


def _default_name(path: Path) -> str:
    """The file's name with what a baseline name cannot hold replaced."""
    return "".join(c if c.isascii() and (c.isalnum() or c in "._-") else "_" for c in path.stem)[
        :64
    ]


class CompareBaselineInput(SheetInput):
    name: BaselineName = None
    threshold_pct: float = Field(
        2.0, ge=0, le=100, description="How much of the drawn pixels may change."
    )
    inline_current: bool = Field(False, description="Return the picture of the sheet as it is.")
    diff_output: str | None = Field(
        None, description="Write a PNG that shows the changed pixels in red."
    )


class PixelBox(Record):
    x0: int
    y0: int
    x1: int
    y1: int


class CompareBaselineOutput(ToolOutput):
    status: Literal["no_baseline", "PASS", "DRIFT"]
    name: str
    detail: str | None = None
    changed_pct_of_content: float | None = None
    changed_pct_of_page: float | None = None
    changed_pixels: int | None = None
    content_pixels: int | None = None
    total_pixels: int | None = None
    threshold_pct: float | None = None
    changed_bbox_px: PixelBox | None = None
    source_changed_since_baseline: bool | None = None
    baseline_renderer: str | None = None
    current_renderer: str | None = None
    diff_output: str | None = None


async def compare_visual_baseline(
    args: CompareBaselineInput, ctx: ToolContext
) -> CompareBaselineOutput:
    path = input_path(args.schematic, "schematic", ".kicad_sch", ctx.settings)
    target = None
    if args.diff_output is not None:
        target = output_path(args.diff_output, ctx.settings, field="diff_output")
        if target.suffix.lower() != ".png":
            raise bad_argument("diff_output", "extension", "The output must end in .png.")
    design = find_hierarchy(path, allowed_roots=ctx.settings.allowed_roots)
    name = args.name or _default_name(path)
    project = _project(design, path)
    saved = baseline.load(baseline.baseline_files(project, name, ctx.settings))
    if saved is None:
        return CompareBaselineOutput(
            status="no_baseline",
            name=name,
            detail=f"There is no baseline {name}. Save one with set_visual_baseline.",
        )
    picture, facts = saved
    drawn = await _draw(ctx, args.schematic, facts.sheet_instance_path)
    current, _, _ = drawn.plot.png(facts.width, None, "white")
    found = baseline.compare(picture, current)
    if facts.renderer != drawn.plot.renderer:
        ctx.warn(
            "renderer_changed",
            f"The baseline was drawn by {facts.renderer}, so some differences may come from that.",
        )
    if args.inline_current:
        ctx.content.append(_image(current))
    if target is not None:
        publish_data(found.picture, target)
    return CompareBaselineOutput(
        status="DRIFT" if found.of_content > args.threshold_pct else "PASS",
        name=name,
        changed_pct_of_content=found.of_content,
        changed_pct_of_page=found.of_page,
        changed_pixels=found.changed,
        content_pixels=found.content,
        total_pixels=found.total,
        threshold_pct=args.threshold_pct,
        changed_bbox_px=PixelBox(**dict(zip(("x0", "y0", "x1", "y1"), found.box, strict=True)))
        if found.box is not None
        else None,
        source_changed_since_baseline=_sha256(drawn) != facts.source_sha256,
        baseline_renderer=facts.renderer,
        current_renderer=drawn.plot.renderer,
        diff_output=str(target) if target is not None else None,
    )
