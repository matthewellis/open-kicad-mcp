# SPDX-License-Identifier: Apache-2.0
"""Plots of a schematic: PDF, SVG, DXF, PostScript and HPGL."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliProbe, Output
from open_kicad_mcp.kicad.export import Exported, Options, export, input_path, output_path
from open_kicad_mcp.kicad.schematic import Hierarchy, SheetInstance
from open_kicad_mcp.kicad.schematic.hierarchy import load_project
from open_kicad_mcp.kicad.schematic.pages import match_pages
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .boards import destination
from .common import ExportOutput, export_facts, read_design
from .variants import require_registered

Pages = Annotated[list[str], Field(min_length=1)]


class SchematicPlotInput(ToolInput):
    schematic: str = Field(description="The design's root .kicad_sch.")
    output: str
    pages: Pages | None = Field(None, description="Page numbers as KiCad shows them.")
    black_and_white: bool = False
    theme: str | None = Field(None, description="Name of a KiCad colour theme.")
    default_font: str | None = None
    exclude_drawing_sheet: bool = False
    drawing_sheet: str | None = Field(None, description="A .kicad_wks file to use instead.")
    define_vars: dict[str, str] | None = Field(None, description="Project variables to override.")
    overwrite: bool = True


class VariantPlotInput(SchematicPlotInput):
    draw_hop_over: bool = Field(
        False, description="Draw hops at wire crossings, in the project's hop size. KiCad 10 only."
    )
    variant: str | None = Field(None, description="Design variant to plot. KiCad 10 only.")


class BackgroundPlotInput(VariantPlotInput):
    no_background_color: bool = False


class SchematicPdfInput(BackgroundPlotInput):
    output: str = Field(description="The PDF file to write.")
    root_only: bool = Field(False, description="Plot only the root sheet.")
    exclude_property_popups: bool = False
    exclude_hierarchical_links: bool = False
    exclude_metadata: bool = False


class SchematicSvgInput(BackgroundPlotInput):
    output: str = Field(
        description="A path ending in .svg gets one page, by default the root sheet. Any other "
        "path is a directory that gets one file per page."
    )


class SchematicDxfInput(VariantPlotInput):
    output: str = Field(description="Directory. It gets one file per page.")


class SchematicPsInput(BackgroundPlotInput):
    output: str = Field(description="Directory. It gets one file per page.")


class SchematicHpglInput(SchematicPlotInput):
    output: str = Field(description="Directory. It gets one .plt file per page.")
    pen_size_mm: float = Field(0.5, gt=0)
    origin: Literal["bottom_left", "centre", "page_fit", "content_fit"] = "bottom_left"


class SchematicPdfOutput(ExportOutput):
    pages: list[str]
    black_and_white: bool


class PlottedPage(Record):
    page: str
    sheet_path: str
    file: str


class SchematicPagesOutput(ExportOutput):
    pages: list[PlottedPage]


class SchematicSvgOutput(SchematicPagesOutput):
    mode: Literal["single_page", "all_pages"]


async def _prepare(
    args: SchematicPlotInput, command: str, ctx: ToolContext
) -> tuple[Hierarchy, Options]:
    hops: bool = getattr(args, "draw_hop_over", False)
    variant: str | None = getattr(args, "variant", None)
    options = (
        Options()
        .value(
            "--drawing-sheet",
            args.drawing_sheet
            and input_path(args.drawing_sheet, "drawing_sheet", ".kicad_wks", ctx.settings),
            field="drawing_sheet",
        )
        .variables(args.define_vars)
        .value("--theme", args.theme, field="theme")
        .switch("--black-and-white", args.black_and_white)
        .switch("--exclude-drawing-sheet", args.exclude_drawing_sheet)
        .value("--default-font", args.default_font, field="default_font")
        .switch("--draw-hop-over", hops)
        .switch("--no-background-color", getattr(args, "no_background_color", False))
    )
    design = read_design(args.schematic, ctx)
    if hops and not _hop_size(design):
        ctx.warn(
            "hops_have_no_size",
            "The project's hop-over size is none, so kicad-cli draws no visible hops. Set "
            "schematic.drawing.hop_over_size_choice in the project file to 1 or more.",
        )
    if variant is not None:
        await CliProbe(ctx.kicad.cli_runner().path).require(command, "--variant")
        require_registered(variant, design.project_file)
        options.value("--variant", variant, field="variant")
    return design, options


def _hop_size(design: Hierarchy) -> Any:
    data: Any = load_project(design.project_file)
    for key in ("schematic", "drawing"):
        data = data.get(key)
        if not isinstance(data, dict):
            return 0
    return data.get("hop_over_size_choice", 0)  # pyright: ignore[reportUnknownVariableType]


def _select(design: Hierarchy, pages: list[str] | None) -> list[SheetInstance]:
    if pages is None:
        return list(design.instances)
    known = [i.page for i in design.instances]
    if unknown := [p for p in pages if p not in known]:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            f"The schematic has no page {', '.join(unknown)}.",
            field="pages",
            reason="unknown_page",
            pages=known,
        )
    return [i for i in design.instances if i.page in pages]


async def export_schematic_pdf(args: SchematicPdfInput, ctx: ToolContext) -> SchematicPdfOutput:
    command = "sch export pdf"
    if args.root_only and args.pages is not None:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT, "Give either pages or root_only.", field="root_only"
        )
    target = output_path(
        destination(args.output, args.variant), ctx.settings, overwrite=args.overwrite
    )
    design, options = await _prepare(args, command, ctx)
    pages = [design.instances[0].page] if args.root_only else args.pages
    plotted = [i.page for i in _select(design, pages)]
    options.joined("--pages", pages, field="pages")
    options.switch("--exclude-pdf-property-popups", args.exclude_property_popups)
    options.switch("--exclude-pdf-hierarchical-links", args.exclude_hierarchical_links)
    options.switch("--exclude-pdf-metadata", args.exclude_metadata)
    done = await export(
        ctx.kicad.cli_runner(),
        command,
        design.root.path,
        Output("plot.pdf", target),
        options,
        overwrite=args.overwrite,
    )
    return SchematicPdfOutput.model_validate(
        {
            **export_facts(done, target, ctx),
            "pages": plotted,
            "black_and_white": args.black_and_white,
        }
    )


async def export_schematic_svg(args: SchematicSvgInput, ctx: ToolContext) -> SchematicSvgOutput:
    command = "sch export svg"
    raw = destination(args.output, args.variant)
    single = raw.lower().endswith(".svg")
    if single and args.pages is not None and len(args.pages) > 1:
        raise OkmError(
            ErrorKind.INVALID_ARGUMENT,
            "An output that ends in .svg gets one page. Give a directory for several.",
            field="pages",
            reason="single_page_output",
        )
    target = output_path(
        raw,
        ctx.settings,
        kind="file" if single else "directory",
        overwrite=args.overwrite,
    )
    design, options = await _prepare(args, command, ctx)
    wanted = _select(design, args.pages)
    if single and args.pages is None:
        wanted = [design.instances[0]]
    if single and len(wanted) > 1:
        raise OkmError(
            ErrorKind.EXTERNAL_TOOL_FAILED,
            f"{len(wanted)} sheets have the page number {wanted[0].page}.",
            reason="page_not_identified",
        )
    done, pages = await _plot_pages(
        command, design, wanted, target, options, ctx, single=single, overwrite=args.overwrite
    )
    return SchematicSvgOutput.model_validate(
        {
            **export_facts(done, target, ctx),
            "mode": "single_page" if single else "all_pages",
            "pages": pages,
        }
    )


async def _plot_pages(
    command: str,
    design: Hierarchy,
    wanted: list[SheetInstance],
    target: Path,
    options: Options,
    ctx: ToolContext,
    *,
    single: bool = False,
    overwrite: bool,
) -> tuple[Exported, list[PlottedPage]]:
    """Plot to one file per page, or the one wanted page to ``target`` itself."""
    pages: list[PlottedPage] = []

    # kicad-cli then ignores --pages and plots the root page only (seen with SVG, DXF and PS),
    # so every page is plotted and the others are dropped.
    def place(staged: Mapping[str, Path]) -> dict[str, Path]:
        sheets = match_pages(design, wanted, staged)
        places = {name: target if single else target / name for name in sheets}
        for name, sheet in sheets.items():
            file = str(places[name])
            pages.append(PlottedPage(page=sheet.page, sheet_path=sheet.sheet_path, file=file))
        return places

    done = await export(
        ctx.kicad.cli_runner(),
        command,
        design.root.path,
        Output("pages", place, "directory"),
        options,
        overwrite=overwrite,
    )
    return done, pages


async def _export_pages(
    args: SchematicPlotInput, raw: str, command: str, extra: Options, ctx: ToolContext
) -> SchematicPagesOutput:
    target = output_path(raw, ctx.settings, kind="directory", overwrite=args.overwrite)
    design, options = await _prepare(args, command, ctx)
    options.args += extra.args
    options.flags += extra.flags
    wanted = _select(design, args.pages)
    done, pages = await _plot_pages(
        command, design, wanted, target, options, ctx, overwrite=args.overwrite
    )
    return SchematicPagesOutput.model_validate({**export_facts(done, target, ctx), "pages": pages})


async def export_schematic_dxf(args: SchematicDxfInput, ctx: ToolContext) -> SchematicPagesOutput:
    raw = destination(args.output, args.variant)
    return await _export_pages(args, raw, "sch export dxf", Options(), ctx)


async def export_schematic_ps(args: SchematicPsInput, ctx: ToolContext) -> SchematicPagesOutput:
    raw = destination(args.output, args.variant)
    return await _export_pages(args, raw, "sch export ps", Options(), ctx)


async def export_schematic_hpgl(args: SchematicHpglInput, ctx: ToolContext) -> SchematicPagesOutput:
    command = "sch export hpgl"
    probe = CliProbe(ctx.kicad.cli_runner().path)
    # KiCad 10 still lists the command, but it only answers that HPGL is no longer supported.
    if not await probe.has_subcommand(command) or await probe.major() >= 10:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "KiCad can plot HPGL up to version 9 only. Use export_schematic_pdf, "
            "export_schematic_dxf or export_schematic_ps instead.",
            capability="sch_export_hpgl",
            detected=await probe.version(),
        )
    origins = ("bottom_left", "centre", "page_fit", "content_fit")
    extra = Options().number("--pen-size", args.pen_size_mm)
    extra.number("--origin", origins.index(args.origin))
    return await _export_pages(args, args.output, command, extra, ctx)
