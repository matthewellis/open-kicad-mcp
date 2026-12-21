# SPDX-License-Identifier: Apache-2.0
"""Plots of a saved board: Gerber, PDF, SVG, DXF and PostScript."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from open_kicad_mcp.errors import ErrorKind, OkmError
from open_kicad_mcp.kicad.cli import CliProbe, Output, output_kind
from open_kicad_mcp.kicad.export import (
    Exported,
    Options,
    Step,
    export,
    export_all,
    input_path,
    output_path,
)
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import Record, ToolInput

from .boards import (
    BOARD,
    SavedBoard,
    board_export,
    destination,
    invalid,
    use_variant,
    warn_unfilled_zones,
)
from .common import ExportOutput, ExportRunsOutput, export_facts

Layers = Annotated[list[str], Field(min_length=1)]
DrillShape = Literal["none", "small", "actual"]
Scale = Annotated[float, Field(gt=0)]


class BoardPlotInput(ToolInput):
    """The options that every board plot has (E9)."""

    board: str = Field(description=BOARD)
    common_layers: list[str] | None = Field(None, description="Layers to draw into every plot.")
    drawing_sheet: str | None = Field(None, description="A .kicad_wks file to use instead.")
    define_vars: dict[str, str] | None = Field(None, description="Project variables to override.")
    subtract_soldermask: bool = Field(
        False, description="Remove silkscreen where the solder mask is open."
    )
    hide_dnp_on_fab_layers: bool = False
    sketch_dnp_on_fab_layers: bool = False
    crossout_dnp_on_fab_layers: bool = False
    check_zones: bool = Field(
        False, description="Refill zones first, in memory only. KiCad 10 only."
    )
    variant: str | None = Field(None, description="Design variant to plot. KiCad 10 only.")
    overwrite: bool = True


class TextOptions(ToolInput):
    exclude_refdes: bool = False
    exclude_value: bool = False
    include_border_title: bool = False


class PadOptions(ToolInput):
    sketch_pads_on_fab_layers: bool = False


class LookOptions(ToolInput):
    black_and_white: bool = False
    theme: str | None = Field(None, description="Name of a KiCad colour theme.")
    mirror: bool = False
    negative: bool = False
    drill_shape: DrillShape | None = Field(
        None, description="How holes are marked. KiCad's default is actual."
    )


class GerbersInput(BoardPlotInput, TextOptions, PadOptions):
    output: str = Field(description="Directory, or a file in single_file mode.")
    mode: Literal["per_layer", "single_file"] = Field(
        "per_layer", description="single_file merges all the given layers into one Gerber."
    )
    layers: Layers | None = Field(None, description="Replaces layer_selection.")
    layer_selection: Literal["fabrication", "all_enabled", "board_plot_settings"] = Field(
        "fabrication",
        description="fabrication: copper, mask, silkscreen and outline. board_plot_settings: the "
        "layers and options saved in the board, so no plot option may be given.",
    )
    include_drill: bool = Field(
        True, description="Also write Excellon drill files, plated and unplated holes apart."
    )
    protel_extensions: bool = Field(True, description="False names every file .gbr.")
    x2: bool = True
    netlist_attributes: bool = True
    aperture_macros: bool = True
    use_drill_file_origin: bool = Field(
        False, description="Measure from the drill/place origin. Drill files follow."
    )
    precision: Literal[5, 6] | None = None
    plot_invisible_text: bool = Field(False, description="KiCad 9 only.")


class DrillFacts(Record):
    format: Literal["excellon"] = "excellon"
    units: Literal["mm"] = "mm"
    separate_plated: bool = True
    origin: Literal["absolute", "plot"]


class GerbersOutput(ExportRunsOutput):
    mode: str
    layers: list[str]
    gerber_files: list[str]
    drill_files: list[str] | None
    job_file: str | None
    emulated_single_file: bool | None = Field(
        description="single_file mode: true when this KiCad has no command for it."
    )
    drill: DrillFacts | None
    zones_checked: bool


class PdfInput(BoardPlotInput, TextOptions, PadOptions, LookOptions):
    output: str = Field(description="File, or a directory in separate mode.")
    layers: Layers | None = Field(None, description="Default: every enabled layer.")
    mode: Literal["single", "separate", "multipage"] = Field(
        "single",
        description="single: all layers on one page. separate: a PDF per layer. multipage: one "
        "PDF with a page per layer.",
    )
    scale: Scale | None = Field(None, description="KiCad 10 only.")
    background_color: str | None = Field(
        None, pattern=r"^#([0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})$", description="KiCad 10 only."
    )
    exclude_property_popups: bool = Field(False, description="KiCad 10 only.")


class SvgInput(BoardPlotInput, PadOptions, LookOptions):
    output: str = Field(description="File, or a directory in multi mode.")
    layers: Layers | None = Field(None, description="Default: every enabled layer.")
    mode: Literal["single", "multi"] = Field("single", description="multi: an SVG per layer.")
    page_size: Literal["page_with_frame", "page", "board_only"] | None = None
    fit_page_to_board: bool = False
    exclude_drawing_sheet: bool = False
    scale: Scale | None = Field(None, description="KiCad 10 only.")


class DxfInput(BoardPlotInput, TextOptions):
    layers: Layers
    output: str = Field(description="Directory, or a file in single mode.")
    mode: Literal["multi", "single"] = Field("multi", description="multi: a DXF per layer.")
    output_units: Literal["mm", "in"] = "mm"
    use_contours: bool = False
    use_drill_origin: bool = False
    drill_shape: DrillShape | None = None
    scale: Scale | None = Field(None, description="KiCad 10 only.")
    use_kicad_font: bool | None = Field(
        None, description="Not offered by the kicad-cli of KiCad 9 or 10."
    )


class PsInput(BoardPlotInput, TextOptions, PadOptions, LookOptions):
    layers: Layers
    output: str = Field(description="Directory, or a file in single mode.")
    mode: Literal["single", "separate"] = Field(
        "separate", description="separate: a file per layer."
    )
    x_scale: float = Field(1.0, ge=0.5, le=2.0)
    y_scale: float = Field(1.0, ge=0.5, le=2.0)
    track_width_correction: float = Field(
        0.0, description="Added to the width of every track and pad, in mm. May be negative."
    )
    force_a4: bool = False


class LayerPlotOutput(ExportOutput):
    mode: str
    layers: list[str]


class LookOutput(LayerPlotOutput):
    black_and_white: bool


class DxfOutput(LayerPlotOutput):
    output_units: str


class ScaleFacts(Record):
    x: float
    y: float


class PsOutput(LayerPlotOutput):
    scale: ScaleFacts
    track_width_correction: float


_SWITCHES = {
    "subtract_soldermask": "--subtract-soldermask",
    "exclude_refdes": "--exclude-refdes",
    "exclude_value": "--exclude-value",
    "include_border_title": "--include-border-title",
    "sketch_pads_on_fab_layers": "--sketch-pads-on-fab-layers",
    "hide_dnp_on_fab_layers": "--hide-DNP-footprints-on-fab-layers",
    "sketch_dnp_on_fab_layers": "--sketch-DNP-footprints-on-fab-layers",
    "crossout_dnp_on_fab_layers": "--crossout-DNP-footprints-on-fab-layers",
    "black_and_white": "--black-and-white",
    "mirror": "--mirror",
    "negative": "--negative",
    "check_zones": "--check-zones",
}
_DRILL_SHAPES = {"none": "0", "small": "1", "actual": "2"}


def _flags(args: BoardPlotInput, ctx: ToolContext) -> Options:
    """The flags of the options that ``args`` has, apart from the layers."""
    options = Options()
    dnp = [name for name in _SWITCHES if "dnp" in name and getattr(args, name)]
    if args.variant is not None and dnp:
        ctx.warn(
            "variant_dnp_not_applied",
            f"KiCad 10 applies {', '.join(dnp)} to the parts that are marked DNP in the board "
            "itself, and not to those that only the variant leaves out.",
        )
    if args.drawing_sheet is not None:
        sheet = input_path(args.drawing_sheet, "drawing_sheet", ".kicad_wks", ctx.settings)
        options.value("--drawing-sheet", sheet, field="drawing_sheet")
    options.variables(args.define_vars)
    for name, flag in _SWITCHES.items():
        options.switch(flag, getattr(args, name, False))
    options.value("--theme", getattr(args, "theme", None), field="theme")
    if shape := getattr(args, "drill_shape", None):
        options.value("--drill-shape-opt", _DRILL_SHAPES[shape], field="drill_shape")
    options.number("--scale", getattr(args, "scale", None))
    return options


def _layers(
    args: BoardPlotInput, board: SavedBoard, wanted: list[str] | None
) -> tuple[list[str], list[str]]:
    """The layers to plot and the common layers, checked against the board."""
    everything = [layer.name for layer in board.layers]
    plotted = everything if wanted is None else board.require_layers(wanted)
    return plotted, board.require_layers(args.common_layers or [], "common_layers")


# Gerber -----------------------------------------------------------------------------------------

FABRICATION = ("F.Mask", "B.Mask", "F.SilkS", "B.SilkS", "Edge.Cuts")
_GERBER_OPTIONS = {
    *("common_layers", "drawing_sheet", "define_vars", "subtract_soldermask"),
    *("hide_dnp_on_fab_layers", "sketch_dnp_on_fab_layers", "crossout_dnp_on_fab_layers"),
    *TextOptions.model_fields,
    *PadOptions.model_fields,
    *("protel_extensions", "x2", "netlist_attributes", "aperture_macros"),
    *("use_drill_file_origin", "precision", "plot_invisible_text"),
}
#: What KiCad calls layers without a name of their own. Plot files are named after these.
_DEFAULT_NAMES = {
    "F.Adhes": "F.Adhesive",
    "B.Adhes": "B.Adhesive",
    "F.SilkS": "F.Silkscreen",
    "B.SilkS": "B.Silkscreen",
    "F.CrtYd": "F.Courtyard",
    "B.CrtYd": "B.Courtyard",
    "Dwgs.User": "User.Drawings",
    "Cmts.User": "User.Comments",
    "Eco1.User": "User.Eco1",
    "Eco2.User": "User.Eco2",
}


def _plotted_layers(board: SavedBoard, files: Sequence[str]) -> list[str]:
    """Which layers KiCad plotted, from its names for the files."""

    def key(name: str) -> str:
        return re.sub(r"\W", "_", name)

    prefix = f"{board.path.stem}-"
    stems = {key(Path(f).stem.removeprefix(prefix)) for f in files}
    return [
        layer.name
        for layer in board.layers
        if key(layer.user_name or _DEFAULT_NAMES.get(layer.name, layer.name)) in stems
    ]


async def _require_invisible_text(command: str, ctx: ToolContext) -> None:
    probe = CliProbe(ctx.kicad.cli_runner().path)
    if not await probe.has_flag(command, "--plot-invisible-text"):
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "kicad-cli can plot invisible text in KiCad 9 only. The option was removed in "
            "KiCad 10.",
            capability="cli_plot_invisible_text",
            detected=await probe.version(),
        )


def _unexpected_count(expected: int, files: Sequence[str]) -> OkmError:
    return OkmError(
        ErrorKind.EXTERNAL_TOOL_FAILED,
        f"kicad-cli wrote {len(files)} plot files where {expected} were expected. Two layers "
        "with the same name would do this.",
        reason="unexpected_file_count",
        tool="kicad-cli",
        produced=sorted(files),
    )


async def export_gerbers(args: GerbersInput, ctx: ToolContext) -> GerbersOutput:
    given = args.model_fields_set
    single = args.mode == "single_file"
    if single and args.layers is None:
        raise invalid("layers", "single_file mode needs layers.", "layers_required")
    if single and args.include_drill and "include_drill" in given:
        raise invalid(
            "include_drill", "single_file mode writes no drill files.", "per_layer_mode_only"
        )
    saved_settings = args.layers is None and args.layer_selection == "board_plot_settings"
    if saved_settings and (clash := sorted(given & _GERBER_OPTIONS)):
        raise invalid(
            clash[0],
            f"board_plot_settings uses the options saved in the board, so {', '.join(clash)} "
            "cannot be given.",
            "conflicts_with_board_plot_settings",
            fields=clash,
        )
    target = output_path(
        destination(args.output, args.variant),
        ctx.settings,
        kind="file" if single else "directory",
        overwrite=args.overwrite,
    )
    async with board_export(args.board, ctx) as board:
        runner = ctx.kicad.cli_runner()
        probe = CliProbe(runner.path)
        merged = single and await probe.has_subcommand("pcb export gerber")
        command = "pcb export gerber" if merged else "pcb export gerbers"

        wanted = args.layers
        if wanted is None and args.layer_selection == "fabrication":
            wanted = [la.name for la in board.layers if la.copper or la.name in FABRICATION]
            if not wanted:
                raise invalid("layers", "The board has no layers to fabricate.", "no_layers")
        layers, common = _layers(args, board, wanted)
        options = _flags(args, ctx)
        options.switch("--no-protel-ext", not args.protel_extensions)
        options.switch("--no-x2", not args.x2)
        options.switch("--no-netlist", not args.netlist_attributes)
        options.switch("--disable-aperture-macros", not args.aperture_macros)
        options.switch("--use-drill-file-origin", args.use_drill_file_origin)
        options.number("--precision", args.precision)
        if args.plot_invisible_text:
            await _require_invisible_text(command, ctx)
            options.switch("--plot-invisible-text", True)
        await use_variant(args.variant, command, board, options, ctx)
        if saved_settings:
            options.switch("--board-plot-params", True)
        elif merged:
            both = board.in_order([*layers, *common])
            options.joined("--layers", both, field="layers")
        elif single:
            options.joined("--layers", layers[:1], field="layers")
            rest = board.in_order([x for x in (*layers, *common) if x != layers[0]])
            options.joined("--common-layers", rest or None, field="layers")
        else:
            options.joined("--layers", layers, field="layers")
            options.joined("--common-layers", common or None, field="common_layers")

        gerbers: list[str] = []
        job: list[str] = []

        def place(staged: Mapping[str, Path]) -> dict[str, Path]:
            plots = [name for name in staged if not name.endswith(".gbrjob")]
            expected = 1 if single else len(layers)
            if not plots or (len(plots) != expected and not saved_settings):
                raise _unexpected_count(expected, plots)
            if single:
                gerbers.append(str(target))
                return {plots[0]: target}
            gerbers.extend(str(target / name) for name in sorted(plots))
            job.extend(str(target / name) for name in staged if name not in plots)
            return {name: target / name for name in staged}

        if merged:
            gerbers.append(str(target))
            steps = [Step(command, Output("plot.gbr", target), options)]
        else:
            steps = [Step(command, Output("gerbers", place, "directory"), options)]
        drills: list[str] = []
        drill = None
        if args.include_drill and not single:
            shifted = args.use_drill_file_origin or (saved_settings and _saved_aux_origin(board))
            drill = DrillFacts(origin="plot" if shifted else "absolute")
            drill_options = (
                Options()
                .value("--format", "excellon", field="include_drill")
                .value("--drill-origin", drill.origin, field="use_drill_file_origin")
                .value("--excellon-units", "mm", field="include_drill")
                .switch("--excellon-separate-th", True)
            )

            def place_drills(staged: Mapping[str, Path]) -> dict[str, Path]:
                drills.extend(str(target / name) for name in sorted(staged))
                return {name: target / name for name in staged}

            output = Output("drill", place_drills, "directory")
            steps.append(Step("pcb export drill", output, drill_options))

        done = await export_all(
            runner, steps, board.path, overwrite=args.overwrite, checked=board.checked
        )
        if saved_settings:
            layers = _plotted_layers(board, gerbers)
            if len(layers) != len(gerbers):
                ctx.warn(
                    "layers_not_identified", "Some plot files could not be matched to a layer."
                )
        warn_unfilled_zones(board, layers, ctx, checked=args.check_zones)
        return GerbersOutput.model_validate(
            {
                **export_facts(done, target, ctx),
                "mode": args.mode,
                "layers": layers,
                "gerber_files": gerbers,
                "drill_files": drills if drill else None,
                "job_file": job[0] if job else None,
                "emulated_single_file": not merged if single else None,
                "drill": drill,
                "zones_checked": args.check_zones,
            }
        )


def _saved_aux_origin(board: SavedBoard) -> bool:
    """Whether the board's plot settings measure from the drill/place origin."""
    setup = board.root.find("setup")
    settings = setup.find("pcbplotparams") if setup is not None else None
    return settings is not None and settings.value_of("useauxorigin") in ("yes", "true")


# Other plots ------------------------------------------------------------------------------------


async def _plot(
    args: BoardPlotInput,
    ctx: ToolContext,
    board: SavedBoard,
    command: str,
    raw_output: str,
    layers: tuple[list[str], list[str]],
    options: Options,
    mode_flag: str,
    *,
    per_layer: bool,
) -> tuple[Exported, dict[str, object]]:
    """Plot to one file, or to a directory with one file for each layer."""
    suffix = f".{command.rsplit(' ', 1)[1]}"
    raw = destination(raw_output, args.variant)
    if per_layer and raw.lower().endswith(suffix):
        raise invalid(
            "output", "This mode writes one file per layer, so give a directory.", "not_a_directory"
        )
    target = output_path(
        raw, ctx.settings, kind="directory" if per_layer else "file", overwrite=args.overwrite
    )
    runner = ctx.kicad.cli_runner()
    await use_variant(args.variant, command, board, options, ctx)
    plotted, common = layers
    if "single" in mode_flag:
        # kicad-cli ignores --common-layers when it draws everything into one plot.
        options.joined("--layers", board.in_order([*plotted, *common]), field="layers")
    else:
        options.joined("--layers", plotted, field="layers")
        options.joined("--common-layers", common or None, field="common_layers")
    options.switch(mode_flag, True)

    def place(staged: Mapping[str, Path]) -> dict[str, Path]:
        if len(staged) != (len(plotted) if per_layer else 1):
            raise _unexpected_count(len(plotted) if per_layer else 1, list(staged))
        return {name: target / name if per_layer else target for name in staged}

    probe = CliProbe(runner.path)
    await probe.require(command, *options.flags)
    directory = per_layer or (output_kind(command, await probe.major(), [mode_flag]) == "directory")
    output = Output("plots", place, "directory") if directory else Output(f"plot{suffix}", target)
    done = await export(
        runner,
        command,
        board.path,
        output,
        options,
        overwrite=args.overwrite,
        checked=board.checked,
    )
    warn_unfilled_zones(board, [*plotted, *common], ctx, checked=args.check_zones)
    return done, {**export_facts(done, target, ctx), "layers": plotted}


async def export_pcb_pdf(args: PdfInput, ctx: ToolContext) -> LookOutput:
    async with board_export(args.board, ctx) as board:
        options = _flags(args, ctx)
        options.value("--bg-color", args.background_color, field="background_color")
        options.switch("--no-property-popups", args.exclude_property_popups)
        _, facts = await _plot(
            args,
            ctx,
            board,
            "pcb export pdf",
            args.output,
            _layers(args, board, args.layers),
            options,
            f"--mode-{args.mode}",
            per_layer=args.mode == "separate",
        )
        return LookOutput.model_validate(
            {**facts, "mode": args.mode, "black_and_white": args.black_and_white}
        )


async def export_pcb_svg(args: SvgInput, ctx: ToolContext) -> LookOutput:
    async with board_export(args.board, ctx) as board:
        options = _flags(args, ctx)
        if args.page_size is not None:
            sizes = ("page_with_frame", "page", "board_only")
            options.number("--page-size-mode", sizes.index(args.page_size))
        options.switch("--fit-page-to-board", args.fit_page_to_board)
        options.switch("--exclude-drawing-sheet", args.exclude_drawing_sheet)
        _, facts = await _plot(
            args,
            ctx,
            board,
            "pcb export svg",
            args.output,
            _layers(args, board, args.layers),
            options,
            f"--mode-{args.mode}",
            per_layer=args.mode == "multi",
        )
        return LookOutput.model_validate(
            {**facts, "mode": args.mode, "black_and_white": args.black_and_white}
        )


async def export_pcb_dxf(args: DxfInput, ctx: ToolContext) -> DxfOutput:
    if args.use_kicad_font is not None:
        raise OkmError(
            ErrorKind.UNSUPPORTED_CAPABILITY,
            "kicad-cli has no option for the font of DXF text.",
            capability="cli_dxf_kicad_font",
            detected=await CliProbe(ctx.kicad.cli_runner().path).version(),
        )
    async with board_export(args.board, ctx) as board:
        options = _flags(args, ctx)
        options.value("--output-units", args.output_units, field="output_units")
        options.switch("--use-contours", args.use_contours)
        options.switch("--use-drill-origin", args.use_drill_origin)
        done, facts = await _plot(
            args,
            ctx,
            board,
            "pcb export dxf",
            args.output,
            _layers(args, board, args.layers),
            options,
            f"--mode-{args.mode}",
            per_layer=args.mode == "multi",
        )
        if not all(b"$INSUNITS" in path.read_bytes() for path in done.files):
            ctx.warn(
                "dxf_units_not_stated",
                "This KiCad does not write the unit into a DXF file. Import it as "
                f"{args.output_units}.",
            )
        return DxfOutput.model_validate(
            {**facts, "mode": args.mode, "output_units": args.output_units}
        )


async def export_pcb_ps(args: PsInput, ctx: ToolContext) -> PsOutput:
    async with board_export(args.board, ctx) as board:
        given = args.model_fields_set
        options = _flags(args, ctx)
        options.number("--x-scale-factor", args.x_scale if "x_scale" in given else None)
        options.number("--y-scale-factor", args.y_scale if "y_scale" in given else None)
        correction = args.track_width_correction if "track_width_correction" in given else None
        options.number("--track-width-correction", correction)
        options.switch("--force-a4", args.force_a4)
        # Checked first, because KiCad 9 lacks the whole command and not only some of its options.
        await CliProbe(ctx.kicad.cli_runner().path).require("pcb export ps")
        _, facts = await _plot(
            args,
            ctx,
            board,
            "pcb export ps",
            args.output,
            _layers(args, board, args.layers),
            options,
            "--mode-multi" if args.mode == "separate" else "--mode-single",
            per_layer=args.mode == "separate",
        )
        return PsOutput.model_validate(
            {
                **facts,
                "mode": args.mode,
                "scale": ScaleFacts(x=args.x_scale, y=args.y_scale),
                "track_width_correction": args.track_width_correction,
            }
        )
