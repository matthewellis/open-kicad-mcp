# SPDX-License-Identifier: Apache-2.0
"""Drill files, position files and the exchange formats of a saved board."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import Field

from open_kicad_mcp.kicad.cli import Output
from open_kicad_mcp.kicad.export import Options, Step, export, export_all, input_path, output_path
from open_kicad_mcp.server import ToolContext
from open_kicad_mcp.toolsets import ToolInput

from .boards import BOARD, board_export, destination, invalid, use_variant, warn_unfilled_zones
from .common import ExportOutput, ExportRunsOutput, export_facts

# Drill files ------------------------------------------------------------------------------------


class DrillInput(ToolInput):
    board: str = Field(description=BOARD)
    output: str = Field(description="Directory.")
    format: Literal["excellon", "gerber"] = "excellon"
    origin: Literal["absolute", "plot"] = Field(
        "absolute", description="plot: the board's drill/place origin."
    )
    separate_plated: bool = Field(
        True, description="Plated and unplated holes in separate files. Always so for gerber."
    )
    excellon_units: Literal["mm", "in"] = "mm"
    excellon_zeros: Literal["decimal", "suppress_leading", "suppress_trailing", "keep"] | None = (
        None
    )
    excellon_oval_format: Literal["route", "alternate"] | None = None
    excellon_mirror_y: bool = False
    excellon_minimal_header: bool = False
    generate_map: bool = Field(False, description="Also draw a drill map.")
    map_format: Literal["pdf", "gerberx2", "ps", "dxf", "svg"] | None = None
    gerber_precision: Literal[5, 6] | None = None
    generate_report: bool = Field(
        False, description="Also write a text report of the hole counts. KiCad 10 only."
    )
    report_path: str | None = Field(
        None, description="Inside output. Default: <board>-drl.rpt in output."
    )
    generate_tenting: bool = Field(
        False,
        description="Also write Gerber files of the vias to tent, cover, plug, cap or fill. "
        "KiCad 10 only.",
    )
    overwrite: bool = True


class DrillOutput(ExportRunsOutput):
    drill_files: list[str]
    map_files: list[str]
    report_file: str | None
    tenting_files: list[str]
    format: str
    units: str
    separate_plated: bool


_PROTECTION = re.compile(r"(tenting|covering|plugging|capping|filling)-")


def _check_drill_options(args: DrillInput) -> None:
    given = args.model_fields_set
    if args.format == "gerber":
        wrong = sorted(f for f in given if f.startswith("excellon_"))
        if not args.separate_plated:
            wrong.append("separate_plated")
        if wrong:
            raise invalid(wrong[0], f"{wrong[0]} is for the excellon format.", "excellon_only")
    elif args.gerber_precision is not None:
        raise invalid("gerber_precision", "gerber_precision is for gerber files.", "gerber_only")
    if args.map_format is not None and not args.generate_map:
        raise invalid("map_format", "map_format needs generate_map.", "needs_generate_map")
    if args.report_path is not None and not args.generate_report:
        raise invalid("report_path", "report_path needs generate_report.", "needs_generate_report")


async def export_drill(args: DrillInput, ctx: ToolContext) -> DrillOutput:
    _check_drill_options(args)
    target = output_path(args.output, ctx.settings, kind="directory", overwrite=args.overwrite)
    async with board_export(args.board, ctx) as opened:
        board = opened.path
        report = target / f"{board.stem}-drl.rpt"
        if args.report_path is not None:
            report = output_path(
                str(target / Path(args.report_path).expanduser()),
                ctx.settings,
                overwrite=args.overwrite,
                field="report_path",
            )
            if not report.is_relative_to(target):
                raise invalid("report_path", "The report must be inside output.", "outside_output")

        excellon = args.format == "excellon"
        options = Options().value("--format", args.format, field="format")
        options.value("--drill-origin", args.origin, field="origin")
        if excellon:
            options.value("--excellon-units", args.excellon_units, field="excellon_units")
            zeros = args.excellon_zeros and args.excellon_zeros.replace("_", "")
            options.value("--excellon-zeros-format", zeros, field="excellon_zeros")
            oval = args.excellon_oval_format
            options.value("--excellon-oval-format", oval, field="excellon_oval_format")
            options.switch("--excellon-mirror-y", args.excellon_mirror_y)
            options.switch("--excellon-min-header", args.excellon_minimal_header)
            options.switch("--excellon-separate-th", args.separate_plated)
        options.number("--gerber-precision", args.gerber_precision)
        options.switch("--generate-map", args.generate_map)
        options.value("--map-format", args.map_format, field="map_format")
        options.switch("--generate-report", args.generate_report)
        options.switch("--generate-tenting", args.generate_tenting and not excellon)

        drills: list[str] = []
        maps: list[str] = []
        tenting: list[str] = []

        def is_tenting(name: str) -> bool:
            return _PROTECTION.match(name.removeprefix(f"{board.stem}-")) is not None

        def place(staged: Mapping[str, Path]) -> dict[str, Path]:
            places: dict[str, Path] = {}
            for name in sorted(staged):
                places[name] = target / name
                kind = drills
                if "-drl_map." in name:
                    kind = maps
                elif is_tenting(name):
                    kind = tenting
                kind.append(str(places[name]))
            return places

        def place_tenting(staged: Mapping[str, Path]) -> dict[str, Path]:
            places = {name: target / name for name in sorted(staged) if is_tenting(name)}
            tenting.extend(map(str, places.values()))
            return places

        command = "pcb export drill"
        # Without a path KiCad writes the report into its working folder.
        extra_output = ("--report-path", Output("report.rpt", report))
        steps = [
            Step(
                command,
                Output("drill", place, "directory"),
                options,
                extra_output if args.generate_report else None,
            )
        ]
        if args.generate_tenting and excellon:
            # kicad-cli writes these files only together with Gerber drill files.
            extra = Options().value("--format", "gerber", field="format")
            extra.value("--drill-origin", args.origin, field="origin")
            extra.switch("--generate-tenting", True)
            steps.append(Step(command, Output("tenting", place_tenting, "directory"), extra))
        done = await export_all(
            ctx.kicad.cli_runner(), steps, board, overwrite=args.overwrite, checked=opened.checked
        )
        if args.generate_tenting and not tenting:
            ctx.warn(
                "no_tenting_files",
                "KiCad wrote no tenting file, because no via of this board has its own tenting, "
                "covering, plugging, capping or filling setting.",
            )
        return DrillOutput.model_validate(
            {
                **export_facts(done, target, ctx),
                "drill_files": drills,
                "map_files": maps,
                "report_file": str(report) if args.generate_report else None,
                "tenting_files": tenting,
                "format": args.format,
                "units": args.excellon_units if excellon else "mm",
                "separate_plated": args.separate_plated,
            }
        )


# Position file ----------------------------------------------------------------------------------


class PositionInput(ToolInput):
    board: str = Field(description=BOARD)
    output: str = Field(description="File.")
    format: Literal["csv", "ascii", "gerber"] = "csv"
    side: Literal["front", "back", "both"] = Field("both", description="gerber needs one side.")
    units: Literal["mm", "in"] = "mm"
    bottom_negate_x: bool = False
    use_drill_file_origin: bool = False
    smd_only: bool = False
    exclude_through_hole: bool = False
    exclude_dnp: bool = False
    gerber_board_edge: bool = Field(False, description="Add the outline to a gerber file.")
    variant: str | None = Field(None, description="Design variant to export. KiCad 10 only.")
    overwrite: bool = True


class PositionOutput(ExportOutput):
    format: str
    side: str
    units: str | None
    row_count: int | None = Field(description="Parts in a csv or ascii file.")


async def export_position_file(args: PositionInput, ctx: ToolContext) -> PositionOutput:
    gerber = args.format == "gerber"
    if gerber and args.side == "both":
        raise invalid("side", "A gerber position file holds one side: front or back.", "one_side")
    if args.gerber_board_edge and not gerber:
        raise invalid("gerber_board_edge", "gerber_board_edge needs format gerber.", "gerber_only")
    if gerber and "units" in args.model_fields_set:
        ctx.warn("units_ignored", "A gerber position file is always in mm.")
    command = "pcb export pos"
    target = output_path(
        destination(args.output, args.variant), ctx.settings, overwrite=args.overwrite
    )
    async with board_export(args.board, ctx) as board:
        options = Options().value("--side", args.side, field="side")
        options.value("--format", args.format, field="format")
        options.value("--units", None if gerber else args.units, field="units")
        options.switch("--bottom-negate-x", args.bottom_negate_x)
        options.switch("--use-drill-file-origin", args.use_drill_file_origin)
        options.switch("--smd-only", args.smd_only)
        options.switch("--exclude-fp-th", args.exclude_through_hole)
        options.switch("--exclude-dnp", args.exclude_dnp)
        options.switch("--gerber-board-edge", args.gerber_board_edge)
        await use_variant(args.variant, command, board, options, ctx)
        done = await export(
            ctx.kicad.cli_runner(),
            command,
            board.path,
            Output("positions", target),
            options,
            overwrite=args.overwrite,
            checked=board.checked,
        )
        text = target.read_text("utf-8", "replace")
        rows = None
        if args.format == "csv":
            rows = max(sum(1 for row in csv.reader(io.StringIO(text)) if row) - 1, 0)
        elif args.format == "ascii":
            rows = sum(1 for line in text.splitlines() if line.strip() and not line.startswith("#"))
        return PositionOutput.model_validate(
            {
                **export_facts(done, target, ctx),
                "format": args.format,
                "side": args.side,
                "units": None if gerber else args.units,
                "row_count": rows,
            }
        )


# Exchange formats -------------------------------------------------------------------------------


class Ipcd356Input(ToolInput):
    board: str = Field(description=BOARD)
    output: str = Field(description="File.")
    overwrite: bool = True


async def export_ipcd356(args: Ipcd356Input, ctx: ToolContext) -> ExportOutput:
    target = output_path(args.output, ctx.settings, overwrite=args.overwrite)
    async with board_export(args.board, ctx) as opened:
        board = opened.path
        done = await export(
            ctx.kicad.cli_runner(),
            "pcb export ipcd356",
            board,
            Output("netlist", target),
            overwrite=args.overwrite,
            checked=opened.checked,
        )
        return ExportOutput.model_validate(export_facts(done, target, ctx))


class GencadInput(ToolInput):
    board: str = Field(description=BOARD)
    output: str = Field(description="File, usually .cad.")
    flip_bottom_pads: bool = False
    unique_pins: bool = False
    unique_footprints: bool = False
    use_drill_origin: bool = False
    store_origin_coord: bool = False
    define_vars: dict[str, str] | None = Field(None, description="Project variables to override.")
    overwrite: bool = True


async def export_gencad(args: GencadInput, ctx: ToolContext) -> ExportOutput:
    target = output_path(args.output, ctx.settings, overwrite=args.overwrite)
    async with board_export(args.board, ctx) as opened:
        board = opened.path
        options = (
            Options()
            .variables(args.define_vars)
            .switch("--flip-bottom-pads", args.flip_bottom_pads)
            .switch("--unique-pins", args.unique_pins)
            .switch("--unique-footprints", args.unique_footprints)
            .switch("--use-drill-origin", args.use_drill_origin)
            .switch("--store-origin-coord", args.store_origin_coord)
        )
        done = await export(
            ctx.kicad.cli_runner(),
            "pcb export gencad",
            board,
            Output("board.cad", target),
            options,
            overwrite=args.overwrite,
            checked=opened.checked,
        )
        return ExportOutput.model_validate(export_facts(done, target, ctx))


class _ExchangeInput(ToolInput):
    board: str = Field(description=BOARD)
    units: Literal["mm", "in"] = "mm"
    precision: int | None = Field(None, ge=0, le=12)
    drawing_sheet: str | None = Field(None, description="A .kicad_wks file to use instead.")
    define_vars: dict[str, str] | None = Field(None, description="Project variables to override.")
    variant: str | None = Field(None, description="Design variant to export. KiCad 10 only.")
    overwrite: bool = True


class Ipc2581Input(_ExchangeInput):
    output: str = Field(description="File: .xml, or .zip when compressed.")
    version: Literal["B", "C"] | None = Field(None, description="IPC-2581 revision. KiCad: C.")
    compress: bool = False
    bom_internal_id_field: str | None = Field(
        None, description="Symbol field with the company's own part number."
    )
    bom_mfg_pn_field: str | None = None
    bom_mfg_field: str | None = None
    bom_dist_pn_field: str | None = None
    bom_dist_value: str | None = Field(None, description="Name of the distributor, as text.")
    bom_revision: str | None = Field(None, description="KiCad 10 only.")


class Ipc2581Output(ExportOutput):
    units: str
    compressed: bool


class OdbInput(_ExchangeInput):
    output: str = Field(description="Archive, or a directory with compression none.")
    compression: Literal["zip", "tgz", "none"] = "zip"
    check_zones: bool = Field(
        False, description="Refill zones first, in memory only. KiCad 10 only."
    )


class OdbOutput(ExportOutput):
    compression: str
    units: str


def _exchange_options(args: _ExchangeInput, ctx: ToolContext) -> Options:
    options = Options().value("--units", args.units, field="units")
    options.number("--precision", args.precision)
    if args.drawing_sheet is not None:
        sheet = input_path(args.drawing_sheet, "drawing_sheet", ".kicad_wks", ctx.settings)
        options.value("--drawing-sheet", sheet, field="drawing_sheet")
    return options.variables(args.define_vars)


async def export_ipc2581(args: Ipc2581Input, ctx: ToolContext) -> Ipc2581Output:
    command = "pcb export ipc2581"
    target = output_path(
        destination(args.output, args.variant), ctx.settings, overwrite=args.overwrite
    )
    async with board_export(args.board, ctx) as board:
        options = _exchange_options(args, ctx)
        options.value("--version", args.version, field="version")
        options.switch("--compress", args.compress)
        for flag, name in (
            ("--bom-col-int-id", "bom_internal_id_field"),
            ("--bom-col-mfg-pn", "bom_mfg_pn_field"),
            ("--bom-col-mfg", "bom_mfg_field"),
            ("--bom-col-dist-pn", "bom_dist_pn_field"),
            ("--bom-col-dist", "bom_dist_value"),
            ("--bom-rev", "bom_revision"),
        ):
            options.value(flag, getattr(args, name), field=name)
        await use_variant(args.variant, command, board, options, ctx)
        done = await export(
            ctx.kicad.cli_runner(),
            command,
            board.path,
            # KiCad names the XML file inside an archive after the archive.
            Output(target.name, target),
            options,
            overwrite=args.overwrite,
            checked=board.checked,
        )
        warn_unfilled_zones(board, board.layers.copper, ctx, checked=False)
        return Ipc2581Output.model_validate(
            {**export_facts(done, target, ctx), "units": args.units, "compressed": args.compress}
        )


async def export_odb(args: OdbInput, ctx: ToolContext) -> OdbOutput:
    command = "pcb export odb"
    directory = args.compression == "none"
    target = output_path(
        destination(args.output, args.variant),
        ctx.settings,
        kind="directory" if directory else "file",
        overwrite=args.overwrite,
    )
    async with board_export(args.board, ctx) as board:
        options = _exchange_options(args, ctx)
        options.value("--compression", args.compression, field="compression")
        options.switch("--check-zones", args.check_zones)
        await use_variant(args.variant, command, board, options, ctx)
        name = "job" if directory else f"job.{args.compression}"
        done = await export(
            ctx.kicad.cli_runner(),
            command,
            board.path,
            Output(name, target, "directory" if directory else "file"),
            options,
            overwrite=args.overwrite,
            checked=board.checked,
        )
        warn_unfilled_zones(board, board.layers.copper, ctx, checked=args.check_zones)
        return OdbOutput.model_validate(
            {
                **export_facts(done, target, ctx),
                "compression": args.compression,
                "units": args.units,
            }
        )
